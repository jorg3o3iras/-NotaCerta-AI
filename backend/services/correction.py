# ============================================================
# ORQUESTRADOR DE CORREÇÃO — Template (EvalBee) + revisão manual
#   - Leitura falhou  -> pede outra foto (não deixa a IA chutar)
#   - Marca duvidosa  -> nota PROVISÓRIA + lista de questões a revisar
#   - Prova em branco ou com a mesma letra em tudo é resultado válido
# ============================================================

import logging
import os
import traceback

from backend.services.concepts import (
    calcular_resultado_correcao,
    erro_correcao,
    validar_gabarito,
    gerar_padrao_gabarito,
)
from backend.services.evalbee import corrigir_com_template_mapping
from backend.services.openai_client import (
    OPENAI_AVAILABLE,
    _pos_processar_resultado,
    corrigir_com_ia_fallback,
    openai_client,
)

# Desligado por padrão. Para ligar: variável de ambiente USAR_IA_FALLBACK=1.
# Mesmo ligado, todo resultado da IA sai marcado para revisão.
USAR_IA_FALLBACK = os.getenv('USAR_IA_FALLBACK', '0') == '1'

MENSAGEM_NOVA_FOTO = (
    '❌ Não foi possível ler as respostas do cartão.\n\n'
    'Tire uma nova foto com:\n'
    '1. Boa iluminação (luz natural, sem sombra)\n'
    '2. Os 4 marcadores pretos visíveis nos cantos\n'
    '3. Foco nítido (segure firme)\n'
    '4. Sem reflexo de flash'
)


def _questao_respondida(q):
    """Compatível com questoes_status que tenha 'respondida' OU só 'resposta'."""
    if 'respondida' in q:
        return bool(q['respondida'])
    resp = q.get('resposta', '')
    return bool(resp and resp not in ('—', '-', ''))


def _aplicar_pos_processamento(resultado):
    """Mantém UMA ÚNICA fonte de verdade para MULTIPLA/branco/revisão."""
    return _pos_processar_resultado(resultado)


def _marcar_revisao(resultado, revisar):
    """Aplicado DEPOIS do pós-processamento, para não ser sobrescrito."""
    resultado['revisar'] = revisar
    resultado['precisa_revisao'] = bool(revisar)
    resultado['nota_provisoria'] = bool(revisar)
    questoes = resultado.get('questoes_status')
    if isinstance(questoes, list):
        for numero, q in enumerate(questoes, start=1):
            if isinstance(q, dict):
                q['revisar'] = numero in revisar
    return resultado


def corrigir_com_gemini_com_padrao(imagem_base64, padrao_gabarito, aluno_nome, serie,
                                   tipo_questoes=4, disciplina='', bncc=None,
                                   mapa_template=None, prova_id=None, aluno_id=None,
                                   valor_nota=10):
    """Correção por template como método principal. Na dúvida, revisão humana."""
    gabarito = (padrao_gabarito or {}).get('gabarito_oficial')
    if not gabarito:
        return erro_correcao(aluno_nome, serie, disciplina, 'Gabarito não disponível')

    total = len(gabarito)
    logging.info(f"📌 CORREÇÃO EVALBEE - {total}Q ({','.join(padrao_gabarito['alternativas'])})")

    try:
        # O evalbee carrega o mapa do banco ou gera o padrão quando necessário
        leitura = corrigir_com_template_mapping(
            imagem_base64, padrao_gabarito, aluno_nome, serie,
            tipo_questoes, disciplina, bncc, mapa_template,
            prova_id=prova_id, aluno_id=aluno_id
        )

        if not leitura or len(leitura['respostas']) != total:
            logging.warning("⚠️ Leitura por template falhou")
            if USAR_IA_FALLBACK and OPENAI_AVAILABLE and openai_client is not None:
                ia = corrigir_com_ia_fallback(
                    imagem_base64, padrao_gabarito, aluno_nome,
                    serie, tipo_questoes, disciplina, bncc, valor_nota
                )
                if ia and not ia.get('erro'):
                    ia['modo'] = 'ia_fallback'
                    return _marcar_revisao(_aplicar_pos_processamento(ia),
                                           list(range(1, total + 1)))
            return erro_correcao(aluno_nome, serie, disciplina, MENSAGEM_NOVA_FOTO)

        respostas = leitura['respostas']
        confiancas = leitura['confiancas']
        revisar = leitura.get('revisar') or [i + 1 for i, c in enumerate(confiancas) if c < 80]
        logging.info(f"📊 respostas={respostas} revisar={revisar}")

        resultado = calcular_resultado_correcao(
            respostas, gabarito, aluno_nome, serie,
            disciplina, tipo_questoes, 'template_evalbee_v4',
            bncc=bncc, confiancas=confiancas, valor_nota=valor_nota
        )
        for chave in ('debug_antes', 'debug_depois'):
            if leitura.get(chave):
                resultado[chave] = leitura[chave]
        resultado['tipo_entrada'] = leitura.get('tipo_entrada', 'desconhecido')
        if leitura.get('metodo'):
            resultado['metodo_usado'] = leitura['metodo']

        return _marcar_revisao(_aplicar_pos_processamento(resultado), revisar)

    except Exception as e:
        logging.error(f"❌ Erro na correção: {e}")
        traceback.print_exc()
        return erro_correcao(aluno_nome, serie, disciplina,
                             'Erro interno na correção. Tente novamente.')
