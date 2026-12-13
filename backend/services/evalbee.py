# ============================================================
# SERVICES/EVALBEE.PY — Motor de detecção fiducial + template (v7)
# ============================================================

import cv2
cv2.setNumThreads(1)

import base64
import itertools
import json
import logging
import traceback
import os
from datetime import datetime

import numpy as np
from psycopg2.extras import RealDictCursor
from collections import defaultdict

from backend.db import get_db_connection

REFERENCIA_W = 1448
REFERENCIA_H = 2048


def calcular_escala(w, h):
    return min(w / REFERENCIA_W, h / REFERENCIA_H)


def detectar_tipo_entrada(gray):
    try:
        brilho_medio = float(np.mean(gray))
        h, w = gray.shape[:2]
        amostra = max(30, min(h, w) // 20)
        cantos = np.concatenate([
            gray[:amostra, :amostra].flatten(),
            gray[:amostra, -amostra:].flatten(),
            gray[-amostra:, :amostra].flatten(),
            gray[-amostra:, -amostra:].flatten(),
        ])
        brilho_cantos = float(np.mean(cantos))
        uniformidade_cantos = float(np.std(cantos))
        quase_branco = float(np.sum(gray > 240) / gray.size)
        if (brilho_cantos > 230 and uniformidade_cantos < 15
                and brilho_medio > 180 and quase_branco > 0.5):
            return 'scanner'
        return 'foto'
    except Exception:
        return 'foto'


def gerar_mapa_template_padrao(total_questoes, alternativas, num_colunas):
    mapa = []
    A4_W, A4_H = 210.0, 297.0
    MARCADOR_SIZE = 10.0
    MARCADOR_MARGIN = 15.0
    IMG_ORIGIN_X = MARCADOR_MARGIN + MARCADOR_SIZE / 2
    IMG_ORIGIN_Y = MARCADOR_MARGIN + MARCADOR_SIZE / 2
    IMG_RANGE_X = A4_W - 2 * IMG_ORIGIN_X
    IMG_RANGE_Y = A4_H - 2 * IMG_ORIGIN_Y
    AREA_LEFT = MARCADOR_MARGIN + MARCADOR_SIZE + 2
    AREA_TOP = MARCADOR_MARGIN + MARCADOR_SIZE + 2
    AREA_RIGHT = A4_W - MARCADOR_MARGIN - 2
    AREA_BOTTOM = A4_H - MARCADOR_MARGIN - 2
    AREA_WIDTH = AREA_RIGHT - AREA_LEFT
    AREA_HEIGHT = AREA_BOTTOM - AREA_TOP
    HEADER_HEIGHT = 52.0
    QUESTOES_TOP = AREA_TOP + HEADER_HEIGHT
    QUESTOES_HEIGHT = AREA_BOTTOM - QUESTOES_TOP
    QUESTOES_PADDING = 5.0
    QUESTOES_INNER_TOP = QUESTOES_TOP + QUESTOES_PADDING
    QUESTOES_INNER_HEIGHT = QUESTOES_HEIGHT - 2 * QUESTOES_PADDING
    if total_questoes > 32:      # evita bolha em cima do marcador inferior
        QUESTOES_INNER_HEIGHT -= 5.0

    if total_questoes <= 12:
        num_colunas = 1
        q_por_coluna = total_questoes
    elif total_questoes <= 26:
        num_colunas = 2
        q_por_coluna = (total_questoes + 1) // 2
    else:
        num_colunas = 2
        q_por_coluna = 18
    num_alts = len(alternativas)
    GAP_COLUNA = 8.0
    col_width = (AREA_WIDTH - GAP_COLUNA * (num_colunas - 1)) / num_colunas
    NUM_WIDTH = 10.0
    NUM_GAP = 2.0
    ALT_LEFT_OFFSET = NUM_WIDTH + NUM_GAP + 2
    for col in range(num_colunas):
        inicio = col * q_por_coluna
        fim = min(inicio + q_por_coluna, total_questoes)
        n_col = fim - inicio
        if n_col <= 0:
            continue
        col_left = AREA_LEFT + col * (col_width + GAP_COLUNA)
        col_right = col_left + col_width
        alt_left = col_left + ALT_LEFT_OFFSET
        alt_right = col_right - 1
        alt_width = alt_right - alt_left
        espacamento_bolha = alt_width / num_alts
        espaco_linha = QUESTOES_INNER_HEIGHT / n_col
        for i in range(n_col):
            num_questao = inicio + i + 1
            y_centro = QUESTOES_INNER_TOP + (i + 0.5) * espaco_linha
            for j, letra in enumerate(alternativas):
                x_centro = alt_left + (j + 0.5) * espacamento_bolha
                x_norm = (x_centro - IMG_ORIGIN_X) / IMG_RANGE_X
                y_norm = (y_centro - IMG_ORIGIN_Y) / IMG_RANGE_Y
                mapa.append({
                    'questao': num_questao, 'alternativa': letra,
                    'x': round(x_norm, 5), 'y': round(y_norm, 5),
                    'x_mm': round(x_centro, 2), 'y_mm': round(y_centro, 2),
                })
    return mapa


def salvar_mapa_template(prova_id, aluno_id, tipo_questoes, quantidade_questoes, num_colunas, mapa_template):
    try:
        conn = get_db_connection()
        if not conn:
            return False
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO cartoes_template
            (prova_id, aluno_id, tipo_questoes, quantidade_questoes, num_colunas, mapa_template)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (prova_id, aluno_id)
            DO UPDATE SET
                mapa_template = EXCLUDED.mapa_template,
                tipo_questoes = EXCLUDED.tipo_questoes,
                quantidade_questoes = EXCLUDED.quantidade_questoes,
                num_colunas = EXCLUDED.num_colunas,
                created_at = CURRENT_TIMESTAMP
        """, (prova_id, aluno_id, tipo_questoes, quantidade_questoes,
              num_colunas, json.dumps(mapa_template)))
        conn.commit()
        cur.close()
        conn.close()
        logging.info(f"💾 Mapa salvo: prova={prova_id}, aluno={aluno_id}, {len(mapa_template)} bolhas")
        return True
    except Exception as e:
        logging.error(f"❌ Erro ao salvar mapa template: {e}")
        traceback.print_exc()
        return False


def carregar_mapa_template(prova_id, aluno_id):
    try:
        conn = get_db_connection()
        if not conn:
            return None
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""
            SELECT mapa_template, num_colunas
            FROM cartoes_template
            WHERE prova_id = %s AND aluno_id = %s
            LIMIT 1
        """, (prova_id, aluno_id))
        row = cur.fetchone()
        cur.close()
        conn.close()
        if row and row['mapa_template']:
            mapa = row['mapa_template']
            if isinstance(mapa, str):
                mapa = json.loads(mapa)
            logging.info(f"✅ Mapa CARREGADO do banco: {len(mapa)} bolhas")
            return mapa
        return None
    except Exception as e:
        logging.warning(f"⚠ Erro ao carregar mapa: {e}")
        return None


def salvar_debug_overlay(img_corrigida, mapa_template, pasta_saida='debug'):
    try:
        h, w = img_corrigida.shape[:2]
        debug_img = img_corrigida.copy()
        for b in mapa_template:
            cx = int(b['x'] * w)
            cy = int(b['y'] * h)
            cv2.circle(debug_img, (cx, cy), 6, (0, 255, 255), 1)
        escala = calcular_escala(w, h)
        min_r = int(10 * escala)
        max_r = int(25 * escala)
        min_dist = int(18 * escala)
        param2 = int(28 * max(1.0, escala))
        gray = cv2.cvtColor(img_corrigida, cv2.COLOR_BGR2GRAY)
        gray_blur = cv2.GaussianBlur(gray, (5, 5), 1)
        circulos = cv2.HoughCircles(
            gray_blur, cv2.HOUGH_GRADIENT, dp=1, minDist=min_dist,
            param1=80, param2=param2, minRadius=min_r, maxRadius=max_r
        )
        n_detectadas = 0
        if circulos is not None:
            circulos = np.round(circulos[0]).astype(int)
            n_detectadas = len(circulos)
            for (x, y, r) in circulos:
                cv2.circle(debug_img, (x, y), r, (0, 255, 0), 2)
        try:
            os.makedirs(pasta_saida, exist_ok=True)
            ts = datetime.now().strftime('%Y%m%d_%H%M%S')
            path = os.path.join(pasta_saida, f'debug_correcao_{ts}.jpg')
            cv2.imwrite(path, debug_img)
            logging.info(f"🐛 Debug salvo em arquivo: {path}")
        except Exception as e:
            logging.info(f"🐛 Arquivo local não salvo (ok no Render): {e}")
        logging.info(f"🐛 Debug: {len(mapa_template)} posições (AMARELO) | {n_detectadas} bolhas reais (VERDE)")
        _, buffer = cv2.imencode('.jpg', debug_img, [cv2.IMWRITE_JPEG_QUALITY, 80])
        b64 = base64.b64encode(buffer).decode('utf-8')
        return f"data:image/jpeg;base64,{b64}"
    except Exception as e:
        logging.error(f"Erro no debug overlay: {e}")
        return None


def calibrar_template_por_hough(img_corrigida, total_questoes, alternativas, num_colunas):
    """CORRIGIDO: exige 50% das bolhas (antes 80%) — rabisco destrói borda."""
    try:
        h, w = img_corrigida.shape[:2]
        escala = calcular_escala(w, h)
        min_r = int(10 * escala)
        max_r = int(25 * escala)
        min_dist = int(18 * escala)
        param2 = int(28 * max(1.0, escala))
        logging.info(f"🔧 Hough: escala={escala:.2f}, min_r={min_r}, max_r={max_r}, param2={param2}")
        gray = cv2.cvtColor(img_corrigida, cv2.COLOR_BGR2GRAY)
        gray_blur = cv2.GaussianBlur(gray, (5, 5), 1)
        circulos = cv2.HoughCircles(
            gray_blur, cv2.HOUGH_GRADIENT, dp=1, minDist=min_dist,
            param1=80, param2=param2, minRadius=min_r, maxRadius=max_r
        )
        if circulos is None:
            logging.warning("🔧 Calibração: HoughCircles não detectou nada")
            return None
        circulos = np.round(circulos[0]).astype(int)
        logging.info(f"🔧 Calibração: {len(circulos)} bolhas detectadas")
        margem_x = int(w * 0.06)
        margem_y = int(h * 0.06)
        bolhas = [(x, y, r) for (x, y, r) in circulos
                  if margem_x < x < w - margem_x and margem_y < y < h - margem_y]
        raios = [r for _, _, r in bolhas]
        raio_mediano = float(np.median(raios)) if raios else float(min_r)
        # CORRIGIDO: 0.80 -> 0.50
        min_esperado = total_questoes * len(alternativas) * 0.50
        if len(bolhas) < min_esperado:
            logging.warning(f"🔧 Calibração: só {len(bolhas)}/{total_questoes * len(alternativas)} bolhas (precisa ≥{min_esperado:.0f})")
            return None
        # CORRIGIDO v4: separa esquerda/direita antes de agrupar por Y.
        # Se não separar, 2 colunas x 10 linhas viram 10 linhas e a calibração desiste à toa.
        # Cada metade tem q_por_coluna = ceil(total/num_colunas) questões.
        q_por_coluna = (total_questoes + num_colunas - 1) // num_colunas if num_colunas else total_questoes
        metades = []
        if num_colunas >= 2:
            metades = [[b for b in bolhas if b[0] < w / 2], [b for b in bolhas if b[0] >= w / 2]]
        else:
            metades = [list(bolhas)]
        linhas_por_metade = []
        for metade in metades:
            if not metade:
                linhas_por_metade.append([])
                continue
            s = sorted(metade, key=lambda b: b[1])
            linhas_m = []
            atual = [s[0]]
            for b in s[1:]:
                if abs(b[1] - atual[-1][1]) < (raio_mediano * 1.8):
                    atual.append(b)
                else:
                    linhas_m.append(atual)
                    atual = [b]
            linhas_m.append(atual)
            min_alts_aceitas = max(2, len(alternativas) - 1)
            linhas_m = [ln for ln in linhas_m if len(ln) >= min_alts_aceitas]
            linhas_por_metade.append(linhas_m)
        # Reconstrói na ordem do cartão: coluna esquerda (Q1..Q10) depois direita (Q11..Q20)
        linhas = []
        for linhas_m in linhas_por_metade:
            linhas.extend(linhas_m)
        logging.info(f"🔧 Calibração v4: {len(linhas)} linhas agrupadas (metades: {[len(x) for x in linhas_por_metade]})")
        if len(linhas) != total_questoes:
            logging.warning(f"🔧 Calibração: {len(linhas)} linhas ≠ {total_questoes} questões")
            return None
        num_alts_esperado = len(alternativas)
        template_calibrado = []
        for idx_linha, linha in enumerate(linhas):
            linha_sorted = sorted(linha, key=lambda b: b[0])
            if len(linha_sorted) > num_alts_esperado:
                y_medio = np.mean([b[1] for b in linha_sorted])
                linha_sorted = sorted(linha_sorted, key=lambda b: abs(b[1] - y_medio))[:num_alts_esperado]
                linha_sorted = sorted(linha_sorted, key=lambda b: b[0])
            for i, letra in enumerate(alternativas):
                if i < len(linha_sorted):
                    x_real, y_real, _ = linha_sorted[i]
                else:
                    if len(linha_sorted) >= 2:
                        x_real = int(linha_sorted[0][0] + (linha_sorted[-1][0] - linha_sorted[0][0]) * (i / (num_alts_esperado - 1)))
                        y_real = int(np.mean([b[1] for b in linha_sorted]))
                    elif len(linha_sorted) == 1:
                        x_real = linha_sorted[0][0]
                        y_real = linha_sorted[0][1]
                    else:
                        continue
                template_calibrado.append({
                    'questao': idx_linha + 1, 'alternativa': letra,
                    'x': round(x_real / w, 5), 'y': round(y_real / h, 5),
                    'x_mm': 0, 'y_mm': 0,
                })
        logging.info(f"✅ Template CALIBRADO: {len(template_calibrado)} bolhas ({len(linhas)} questões × {num_alts_esperado} alternativas)")
        return template_calibrado
    except Exception as e:
        logging.error(f"❌ Erro na calibração: {e}")
        traceback.print_exc()
        return None


# ═══════════════════════════════════════════════════════════════════
# v7 — LEITURA SEGURA: na dúvida, manda revisar em vez de chutar
# ═══════════════════════════════════════════════════════════════════
PX_MM = 10                   # imagem retificada: 10 px = 1 mm
RETIF_W, RETIF_H = 1700, 2570  # distância entre centros dos marcadores: 170 x 257 mm
RAIO_MEDIDA_MM = 2.3         # AJUSTE: deve ser menor que o raio da bolha impressa
LIMIAR_MARCADA = 0.30        # quanto da bolha precisa estar pintado (acima da vazia)
LIMIAR_VAZIA = 0.08          # abaixo disso é claramente vazia


def detectar_marcadores_fiduciais_v4(gray):
    """Procura 4 quadrados CHEIOS que formem um retângulo na proporção do cartão."""
    h, w = gray.shape[:2]
    area_img = w * h
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    bloco = max(31, (min(h, w) // 8) | 1)
    binarias = [
        cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, bloco, 15),
        cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1],
    ]
    cand = []
    for binaria in binarias:
        contornos, _ = cv2.findContours(binaria, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for c in contornos:
            area = cv2.contourArea(c)
            if not (area_img * 0.0004 < area < area_img * 0.03):
                continue
            (_, _), (rw, rh), _ = cv2.minAreaRect(c)
            if min(rw, rh) <= 0 or max(rw, rh) / min(rw, rh) > 1.4:
                continue
            if area / (rw * rh) < 0.85:      # círculo dá 0.78: elimina bolha pintada
                continue
            x, y, bw, bh = cv2.boundingRect(c)
            mask = np.zeros((bh, bw), np.uint8)
            cv2.drawContours(mask, [c - (x, y)], -1, 255, -1)
            if cv2.mean(binaria[y:y + bh, x:x + bw], mask=mask)[0] < 185:  # quadrado preto; aceita o furo branco central (~80% preto)
                continue
            mo = cv2.moments(c)
            p = (mo['m10'] / mo['m00'], mo['m01'] / mo['m00'])
            if all(np.hypot(p[0] - q[0][0], p[1] - q[0][1]) > 10 for q in cand):
                cand.append((p, area))
    if len(cand) < 4:
        return None
    cantos = [(0, 0), (w, 0), (0, h), (w, h)]
    grupos = [sorted(cand, key=lambda c: np.hypot(c[0][0] - x, c[0][1] - y))[:5] for x, y in cantos]
    melhor, melhor_nota = None, 0
    for comb in itertools.product(*grupos):
        pts = [c[0] for c in comb]
        if len(set(pts)) < 4:
            continue
        areas = [c[1] for c in comb]
        if max(areas) / min(areas) > 2.0:
            continue
        (x1, y1), (x2, y2), (x3, y3), (x4, y4) = pts   # tl, tr, bl, br
        if not (x1 < x2 and x3 < x4 and y1 < y3 and y2 < y4):   # não deixa trocar cantos
            continue
        tl, tr, bl, br = (np.array(p) for p in pts)
        larg = (np.linalg.norm(tr - tl) + np.linalg.norm(br - bl)) / 2
        alt = (np.linalg.norm(bl - tl) + np.linalg.norm(br - tr)) / 2
        prop = min(larg, alt) / max(larg, alt)
        if not 0.56 < prop < 0.76:           # esperado 170/257 = 0.66
            continue
        nota = larg * alt
        if nota > melhor_nota:
            melhor_nota, melhor = nota, dict(zip(('tl', 'tr', 'bl', 'br'), pts))
    return melhor


def corrigir_perspectiva(img, marcadores):
    """Sempre gera o mesmo tamanho, então 1 mm é sempre PX_MM pixels."""
    tl, tr, bl, br = (marcadores[k] for k in ('tl', 'tr', 'bl', 'br'))
    if np.linalg.norm(np.subtract(tr, tl)) > np.linalg.norm(np.subtract(bl, tl)):
        tl, tr, bl, br = bl, tl, br, tr      # foto deitada: gira 90°
    origem = np.float32([tl, tr, bl, br])
    destino = np.float32([[0, 0], [RETIF_W, 0], [0, RETIF_H], [RETIF_W, RETIF_H]])
    M = cv2.getPerspectiveTransform(origem, destino)
    return cv2.warpPerspective(img, M, (RETIF_W, RETIF_H), borderValue=(255, 255, 255))


def _mascara_tinta(img):
    """Remove sombra (divide pelo fundo) e separa caneta/lápis do papel."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    peq = cv2.resize(gray, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA)
    fundo = cv2.medianBlur(cv2.dilate(peq, np.ones((31, 31), np.uint8)), 21)
    fundo = cv2.resize(fundo, (gray.shape[1], gray.shape[0]))
    plano = cv2.divide(gray, fundo, scale=255)
    escuro = cv2.threshold(plano, 180, 255, cv2.THRESH_BINARY_INV)[1]
    azul = cv2.inRange(cv2.cvtColor(img, cv2.COLOR_BGR2HSV), (90, 70, 40), (140, 255, 255))
    return cv2.bitwise_or(escuro, azul)


def _preenchimento(tinta, b, raio_mm):
    h, w = tinta.shape
    cx, cy, r = int(round(b['x'] * w)), int(round(b['y'] * h)), int(raio_mm * PX_MM)
    if cx - r < 0 or cy - r < 0 or cx + r >= w or cy + r >= h:
        return None
    roi = tinta[cy - r:cy + r + 1, cx - r:cx + r + 1]
    mask = np.zeros_like(roi)
    cv2.circle(mask, (r, r), r, 255, -1)
    return cv2.mean(roi, mask=mask)[0] / 255.0


def template_alinhado(img, mapa_template):
    """Toda posição do template precisa ter algo impresso. Detecta cartão
    de cabeça para baixo, marcador errado ou cartão de outro modelo."""
    tinta = _mascara_tinta(img)
    valores = [_preenchimento(tinta, b, 4.0) for b in mapa_template]
    return sum(1 for v in valores if v is not None and v > 0.05) / max(1, len(valores))


def corrigir_por_template_evalbee_v2(img_corrigida, mapa_template, alternativas, debug=False):
    tinta = _mascara_tinta(img_corrigida)
    medidas = [(b, _preenchimento(tinta, b, RAIO_MEDIDA_MM)) for b in mapa_template]
    if any(v is None for _, v in medidas):
        logging.error("❌ Template com bolha fora da imagem")
        return [], []
    # Linha de base por letra: desconta a tinta da letra impressa dentro da bolha
    geral = float(np.median([v for _, v in medidas]))
    base = {a: min(float(np.percentile([v for b, v in medidas if b['alternativa'] == a], 25)), geral + 0.08)
            for a in alternativas}
    por_questao = defaultdict(list)
    for b, v in medidas:
        por_questao[b['questao']].append((b['alternativa'], max(0.0, v - base[b['alternativa']])))

    respostas, confiancas = [], []
    for q in sorted(por_questao):
        ordem = sorted(por_questao[q], key=lambda t: t[1], reverse=True)
        (letra, maior), segundo = ordem[0], ordem[1][1]
        if maior < LIMIAR_VAZIA:
            resp, conf = '', 95
        elif maior >= LIMIAR_MARCADA and segundo < max(LIMIAR_VAZIA, maior * 0.25):
            resp, conf = letra, 96
        elif segundo >= LIMIAR_MARCADA and segundo >= maior * 0.70:
            resp, conf = 'MULTIPLA', 90
        else:  # marca fraca, rasura, apagado mal feito: humano decide
            resp, conf = letra, 40
        respostas.append(resp)
        confiancas.append(conf)
        logging.info(f"Q{q}: {resp!r} conf={conf} " + str({a: round(v, 2) for a, v in por_questao[q]}))
    return respostas, confiancas


def preparar_imagem_para_template(imagem_base64, mapa_template=None):
    try:
        raw = imagem_base64[0] if isinstance(imagem_base64, tuple) else imagem_base64
        if not raw:
            return None, False
        if raw.strip().startswith('data:'):
            raw = raw.split(',', 1)[1]
        img = cv2.imdecode(np.frombuffer(base64.b64decode(''.join(raw.split())), np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None, False
        marcadores = detectar_marcadores_fiduciais_v4(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
        if not marcadores:
            logging.warning("⚠ 4 marcadores não encontrados — tire outra foto")
            return None, False
        reta = corrigir_perspectiva(img, marcadores)
        if mapa_template:
            opcoes = [reta, cv2.rotate(reta, cv2.ROTATE_180)]
            notas = [template_alinhado(o, mapa_template) for o in opcoes]
            i = int(np.argmax(notas))
            if notas[i] < 0.95:
                logging.warning(f"⚠ Template não encaixa no cartão ({notas[i]:.0%}) — recusado")
                return None, False
            reta = opcoes[i]
        return reta, True
    except Exception as e:
        logging.error(f"❌ Prepara imagem: {e}")
        return None, False


def corrigir_com_template_mapping(imagem_base64, padrao_gabarito, aluno_nome, serie,
                                  tipo_questoes=4, disciplina='', bncc=None,
                                  mapa_template=None, prova_id=None, aluno_id=None):
    total_questoes = padrao_gabarito['total_questoes']
    alternativas = padrao_gabarito['alternativas']
    num_colunas = 1 if total_questoes <= 12 else 2
    if total_questoes > 36:
        logging.error("❌ O layout atual só comporta 36 questões")
        return None
    if not mapa_template and prova_id and aluno_id:
        mapa_template = carregar_mapa_template(prova_id, aluno_id)
    # Mapas com x_mm == 0 foram gravados pela calibração antiga (contaminados)
    if (not mapa_template or len(mapa_template) != total_questoes * len(alternativas)
            or any(not b.get('x_mm') for b in mapa_template)):
        mapa_template = gerar_mapa_template_padrao(total_questoes, alternativas, num_colunas)
    img_corr, ok = preparar_imagem_para_template(imagem_base64, mapa_template)
    if not ok:
        return None
    respostas, confiancas = corrigir_por_template_evalbee_v2(img_corr, mapa_template, alternativas)
    if not respostas:
        return None
    revisar = [i + 1 for i, c in enumerate(confiancas) if c < 80]
    return {
        'respostas': respostas,
        'confiancas': confiancas,
        'revisar': revisar,
        'precisa_revisao': bool(revisar),
        'metodo': 'evalbee_v4',
        'debug_antes': salvar_debug_overlay(img_corr, mapa_template, pasta_saida='debug'),
        'debug_depois': None,
        'tipo_entrada': detectar_tipo_entrada(cv2.cvtColor(img_corr, cv2.COLOR_BGR2GRAY)),
    }
