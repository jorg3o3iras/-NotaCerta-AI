import hashlib
import json
import logging
import traceback

from flask import Blueprint, jsonify, request
from psycopg2.extras import RealDictCursor

from backend.auth import get_escola_id
from backend.cache import get_cache_correcao, get_cache_key, set_cache_correcao
from backend.db import get_db_connection
from backend.services.concepts import (
    calcular_resultado_correcao, gerar_padrao_gabarito, identificar_disciplina,
    validar_gabarito,
)
from backend.services.correction import corrigir_com_gemini_com_padrao
from backend.services.openai_client import _pos_processar_resultado
from backend.services.qrcode_utils import extrair_dados_qrcode

correcao_bp = Blueprint('correcao', __name__, url_prefix='/api')


class ErroRota(Exception):
    def __init__(self, mensagem, status=400):
        super().__init__(mensagem)
        self.status = status


def _falha(mensagem, status, **extra):
    return jsonify({'sucesso': False, 'erro': mensagem, **extra}), status


def _carregar_prova(prova_id, aluno_id):
    """Busca prova + aluno, confere a escola e prepara o gabarito."""
    try:
        escola_sessao = get_escola_id()
    except PermissionError as e:
        raise ErroRota(str(e), 403)
    conn = get_db_connection()
    if not conn:
        raise ErroRota('Banco indisponível', 503)
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""SELECT p.*, a.nome AS aluno_nome, a.escola_id AS aluno_escola_id,
            t.serie AS turma_serie, t.nome AS turma_nome, e.nome AS escola_nome
            FROM provas p LEFT JOIN alunos a ON a.id = %s
            LEFT JOIN turmas t ON a.turma_id = t.id
            LEFT JOIN escolas e ON a.escola_id = e.id WHERE p.id = %s""",
            (aluno_id, prova_id))
        dados = cur.fetchone()
        cur.close()
    finally:
        conn.close()
    if not dados or not dados.get('aluno_nome'):
        raise ErroRota('Prova ou aluno não encontrado', 404)
    if escola_sessao is not None and dados.get('aluno_escola_id') != escola_sessao:
        raise ErroRota('Acesso negado a este aluno', 403)

    gabarito = dados.get('gabarito') or []
    if not gabarito:
        raise ErroRota('Gabarito não cadastrado')
    try:
        tipo_q = int(dados.get('tipo_questoes') or 4)
    except (TypeError, ValueError):
        tipo_q = 4
    if not validar_gabarito(gabarito, tipo_q):
        raise ErroRota('Gabarito inválido')

    return {
        'dados': dados,
        'tipo_q': tipo_q,
        'padrao': gerar_padrao_gabarito(gabarito, tipo_q),
        'nome': dados.get('aluno_nome'),
        'serie': dados.get('turma_serie') or dados.get('serie') or '1º Ano',
        'bncc': dados.get('bncc') or [],
        'disciplina': dados.get('disciplina') or '',
        'titulo': dados.get('titulo') or '',
        'valor_nota': dados.get('valor_nota') or 10,
    }


def _completar(resultado, prova):
    """Preenche os campos que o histórico e a tela esperam."""
    bncc = prova['bncc']
    for i, q in enumerate(resultado.get('questoes_status', [])):
        q['bncc'] = bncc[i] if i < len(bncc) and bncc[i] else ''
    if not resultado.get('confianca_por_questao'):
        resultado['confianca_por_questao'] = [70] * resultado.get('total', 20)
        resultado['confianca'] = 70
    resultado['tipo_avaliacao'] = identificar_disciplina(
        prova['titulo'], prova['disciplina'], prova['serie'])
    resultado['disciplina'] = prova['disciplina']
    resultado['bncc'] = bncc


def _salvar_historico(resultado, prova, prova_id, aluno_id):
    """Retorna True somente se a nota foi mesmo gravada."""
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False
        cur = conn.cursor()
        valores = (
            resultado.get('respostas_detectadas', []), resultado.get('acertos', 0),
            resultado.get('nota', 0), resultado.get('total', 0),
            resultado.get('modo', 'ia'), prova['disciplina'], resultado.get('tipo_avaliacao'),
            json.dumps(resultado.get('questoes_status', [])), resultado.get('confianca', 70),
            json.dumps(resultado.get('confianca_por_questao', [])), prova['bncc'],
        )
        cur.execute("SELECT id FROM historico WHERE prova_id=%s AND aluno_id=%s",
                    (prova_id, aluno_id))
        if cur.fetchone():
            cur.execute("""UPDATE historico SET respostas=%s::text[], acertos=%s,
                nota=%s, total=%s, tipo_correcao=%s, disciplina=%s, tipo_avaliacao=%s,
                questoes_status=%s::jsonb, confianca=%s, confianca_por_questao=%s::jsonb,
                bncc=%s::text[], data_correcao=CURRENT_TIMESTAMP
                WHERE prova_id=%s AND aluno_id=%s""", valores + (prova_id, aluno_id))
        else:
            cur.execute("""INSERT INTO historico (respostas, acertos, nota, total,
                tipo_correcao, disciplina, tipo_avaliacao, questoes_status, confianca,
                confianca_por_questao, bncc, prova_id, aluno_id)
                VALUES (%s::text[],%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb,%s::text[],%s,%s)""",
                valores + (prova_id, aluno_id))
        conn.commit()
        cur.close()
        return True
    except Exception as e:
        logging.error(f"⚠️ Salvar histórico: {e}")
        return False
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _corrigir(imagem, prova, prova_id, aluno_id, salvar):
    resultado = corrigir_com_gemini_com_padrao(
        imagem, prova['padrao'], prova['nome'], prova['serie'], prova['tipo_q'],
        prova['disciplina'], bncc=prova['bncc'], prova_id=prova_id, aluno_id=aluno_id,
        valor_nota=prova['valor_nota'])
    if resultado.get('erro'):
        return resultado
    _completar(resultado, prova)
    # Nota provisória NÃO é gravada: espera /corrigir/confirmar
    resultado['salvo'] = False
    if salvar and not resultado.get('precisa_revisao'):
        resultado['salvo'] = _salvar_historico(resultado, prova, prova_id, aluno_id)
    return resultado


@correcao_bp.route('/corrigir', methods=['POST'])
def corrigir_com_ia():
    try:
        data = request.json or {}
        imagem = data.get('imagem')
        prova_id, aluno_id = data.get('prova_id'), data.get('aluno_id')
        if not imagem or not prova_id or not aluno_id:
            return _falha('Imagem, prova e aluno são obrigatórios', 400)
        prova = _carregar_prova(prova_id, aluno_id)   # permissão ANTES do cache
        chave = get_cache_key(hashlib.md5(imagem.encode()).hexdigest(), prova_id, aluno_id)
        cached = get_cache_correcao(chave)
        if cached:
            return jsonify(cached)
        resultado = _corrigir(imagem, prova, prova_id, aluno_id, salvar=True)
        if resultado.get('erro'):
            return jsonify(resultado), 400
        if resultado['salvo']:                        # só guarda nota definitiva
            set_cache_correcao(chave, resultado)
        return jsonify(resultado)
    except ErroRota as e:
        return _falha(str(e), e.status)
    except Exception as e:
        logging.error(f"❌ Erro correção: {e}")
        traceback.print_exc()
        return _falha('Erro interno na correção', 500)


@correcao_bp.route('/corrigir-automatico', methods=['POST'])
def corrigir_automatico():
    try:
        data = request.json or {}
        imagem = data.get('imagem')
        if not imagem:
            return _falha('Imagem obrigatória', 400)
        info_qr = extrair_dados_qrcode(imagem)
        if not info_qr:
            return _falha('Não foi possível ler o QR Code', 404,
                          dicas=['QR visível?', 'Foto nítida?', 'QR amassado?', 'Cartão do sistema?'])
        prova_id, aluno_id = info_qr.get('prova_id'), info_qr.get('aluno_id')
        if not prova_id or not aluno_id:
            return _falha('QR sem dados de aluno/prova', 400)
        prova = _carregar_prova(prova_id, aluno_id)
        resultado = _corrigir(imagem, prova, prova_id, aluno_id,
                              salvar=data.get('salvar_auto', True))
        if resultado.get('erro'):
            return _falha(resultado['erro'], 400, aluno=prova['nome'], prova=prova['titulo'])
        resultado.update({
            'sucesso': True, 'qr_lido': info_qr, 'aluno': prova['nome'],
            'aluno_id': aluno_id, 'prova_id': prova_id, 'prova_titulo': prova['titulo'],
            'escola_nome': prova['dados'].get('escola_nome') or '',
            'turma_nome': prova['dados'].get('turma_nome') or '',
            'escola_id': info_qr.get('escola_id'), 'turma_id': info_qr.get('turma_id'),
            'serie': prova['serie'],
        })
        return jsonify(resultado)
    except ErroRota as e:
        return _falha(str(e), e.status)
    except Exception as e:
        logging.error(f"❌ automático: {e}")
        traceback.print_exc()
        return _falha('Erro interno na correção', 500)


@correcao_bp.route('/corrigir/confirmar', methods=['POST'])
def confirmar_correcao():
    """O professor envia TODAS as respostas já conferidas; a nota é recalculada aqui."""
    try:
        data = request.json or {}
        prova_id, aluno_id = data.get('prova_id'), data.get('aluno_id')
        respostas = data.get('respostas')
        if not prova_id or not aluno_id or not isinstance(respostas, list):
            return _falha('Prova, aluno e respostas são obrigatórios', 400)
        prova = _carregar_prova(prova_id, aluno_id)
        padrao = prova['padrao']
        validas = set(padrao['alternativas']) | {'', 'MULTIPLA'}
        if (len(respostas) != len(padrao['gabarito_oficial'])
                or any(not isinstance(r, str) or r not in validas for r in respostas)):
            return _falha('Lista de respostas inválida', 400)
        resultado = calcular_resultado_correcao(
            respostas, padrao['gabarito_oficial'], prova['nome'], prova['serie'],
            prova['disciplina'], prova['tipo_q'], 'revisao_manual', bncc=prova['bncc'],
            confiancas=[100] * len(respostas), valor_nota=prova['valor_nota'])
        resultado = _pos_processar_resultado(resultado)
        resultado['confianca_por_questao'] = [100] * len(respostas)
        resultado['confianca'] = 100
        resultado['modo'] = 'revisao_manual'
        _completar(resultado, prova)
        if not _salvar_historico(resultado, prova, prova_id, aluno_id):
            return _falha('Não foi possível salvar a nota', 500)
        resultado.update({'sucesso': True, 'salvo': True, 'precisa_revisao': False,
                          'nota_provisoria': False, 'revisar': []})
        return jsonify(resultado)
    except ErroRota as e:
        return _falha(str(e), e.status)
    except Exception as e:
        logging.error(f"❌ Confirmar: {e}")
        traceback.print_exc()
        return _falha('Erro interno ao confirmar', 500)
