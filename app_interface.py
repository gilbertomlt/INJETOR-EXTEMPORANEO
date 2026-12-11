# -*- coding: utf-8 -*-
"""
Servidor Web local para injeção de NF-e (Modelo 55) e NFC-e (Modelo 65) de saída
extemporâneas (COD_SIT = 01) no SPED EFD ICMS/IPI.

Executa 100% localmente (127.0.0.1) sem enviar dados fiscais para a internet
e utiliza os diálogos nativos do próprio navegador em primeiro plano (sem janelas
Tkinter ocultas em segundo plano), além de leitura direta por caminho do disco.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import traceback
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from sped_extemporaneo import (
    ConfigE116Competencia,
    SpedContext,
    analisar_xmls_para_sped,
    carregar_sped,
    carregar_sped_bytes,
    injetar_extemporaneas_no_sped,
)

BASE_DIR = Path(__file__).resolve().parent
UI_HTML_PATH = BASE_DIR / "ui_index.html"


class AppState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sped: SpedContext | None = None
        self.caminhos_xml: list[str] = []
        self.uploads_xml: list[tuple[str, bytes]] = []
        self.ultima_analise: dict[str, Any] | None = None
        self.ultimo_resultado: dict[str, Any] | None = None

    def reset_xmls(self) -> None:
        self.caminhos_xml = []
        self.uploads_xml = []
        self.ultima_analise = None


STATE = AppState()


def _limpar_caminho_digitado(s: str) -> str:
    return s.strip().strip('"').strip("'")


def _parse_multipart_files(content_type: str, body: bytes) -> list[tuple[str, bytes]]:
    """Parser leve de multipart/form-data compatível com Python 3.11..3.14+ (sem módulo cgi)."""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.IGNORECASE)
    if not m:
        raise ValueError("Cabeçalho multipart/form-data sem boundary válido.")
    boundary_str = m.group(1) or m.group(2)
    boundary = ("--" + boundary_str).encode("utf-8")

    parts = body.split(boundary)
    arquivos: list[tuple[str, bytes]] = []
    for part in parts[1:]:
        if part.startswith(b"--") or not part.strip():
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        elif part.startswith(b"\n"):
            part = part[1:]

        sep = b"\r\n\r\n"
        idx = part.find(sep)
        sep_len = 4
        if idx == -1:
            sep = b"\n\n"
            idx = part.find(sep)
            sep_len = 2
        if idx == -1:
            continue

        raw_headers = part[:idx].decode("utf-8", errors="replace")
        content = part[idx + sep_len :]
        if content.endswith(b"\r\n"):
            content = content[:-2]
        elif content.endswith(b"\n"):
            content = content[:-1]

        fn_match = re.search(r'filename="([^"]*)"', raw_headers, re.IGNORECASE)
        if fn_match and fn_match.group(1):
            fname = fn_match.group(1).replace("\\", "/").lstrip("/")
            if fname.lower().endswith((".xml", ".zip")):
                arquivos.append((fname, content))
    return arquivos


def _sugerir_caminho_saida(caminho_sped: str) -> str:
    p = Path(caminho_sped)
    stem = p.stem
    if stem.endswith("_Original"):
        novo = stem[:-9] + "_ComExtemporaneas.txt"
    elif stem.endswith("_ComExtemporaneas"):
        novo = stem + "_Novo.txt"
    else:
        novo = stem + "_ComExtemporaneas.txt"
    return str(p.with_name(novo))


def _reanalisar_lote_atual() -> dict[str, Any]:
    if STATE.sped is None:
        raise ValueError("Carregue primeiro o arquivo SPED base (.txt) na Etapa 1.")
    analise = analisar_xmls_para_sped(
        STATE.sped,
        caminhos=STATE.caminhos_xml,
        uploads=STATE.uploads_xml,
    )
    STATE.ultima_analise = analise
    return {
        "fontes_disco": list(STATE.caminhos_xml),
        "qtd_uploads_navegador": len(STATE.uploads_xml),
        "resumo": analise["resumo"],
    }


class SpedInjectorHTTPHandler(BaseHTTPRequestHandler):
    server_version = "SpedExtemporaneoLocal/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send_json(self, data: dict[str, Any], status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path

        if route in ("/", "/index.html"):
            if not UI_HTML_PATH.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "ui_index.html não encontrado.")
                return
            html_bytes = UI_HTML_PATH.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html_bytes)
            return

        if route == "/api/workspace-info":
            txts = []
            for fp in sorted(BASE_DIR.glob("*.txt")):
                txts.append({
                    "nome": fp.name,
                    "caminho": str(fp.resolve()),
                    "tamanho_kb": round(fp.stat().st_size / 1024, 1),
                    "gerado": fp.stem.endswith("_ComExtemporaneas"),
                })
            pasta_teste = BASE_DIR / "xmls_teste_exemplo"
            with STATE.lock:
                sped_resumo = STATE.sped.resumo_dict() if STATE.sped else None
                caminho_saida_sug = _sugerir_caminho_saida(STATE.sped.caminho) if STATE.sped else ""
            self._send_json({
                "ok": True,
                "workspace": str(BASE_DIR),
                "arquivos_txt": txts,
                "pasta_teste": str(pasta_teste.resolve()) if pasta_teste.is_dir() else "",
                "sped_atual": sped_resumo,
                "caminho_saida_sugerido": caminho_saida_sug,
            })
            return

        if route == "/api/download-output":
            with STATE.lock:
                res = STATE.ultimo_resultado
            if not res or not os.path.isfile(res["caminho_saida"]):
                self.send_error(HTTPStatus.NOT_FOUND, "Nenhum arquivo gerado disponível para download.")
                return
            p_out = Path(res["caminho_saida"])
            raw = p_out.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/plain; charset=iso-8859-1")
            self.send_header("Content-Disposition", f'attachment; filename="{p_out.name}"')
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Rota não encontrada.")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if route == "/api/upload-sped":
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0:
                    raise ValueError("Arquivo SPED vazio ou não recebido.")
                raw_sped = self.rfile.read(length)
                raw_name = urllib.parse.unquote(self.headers.get("X-Filename") or "SpedICMS_Selecionado.txt")
                safe_name = os.path.basename(raw_name.replace("\\", "/")) or "SpedICMS_Selecionado.txt"
                caminho_ref = str((BASE_DIR / safe_name).resolve())

                sped_ctx = carregar_sped_bytes(raw_sped, caminho_ref)
                with STATE.lock:
                    STATE.sped = sped_ctx
                    response: dict[str, Any] = {
                        "ok": True,
                        "sped": sped_ctx.resumo_dict(),
                        "caminho_saida_sugerido": _sugerir_caminho_saida(sped_ctx.caminho),
                    }
                    if STATE.caminhos_xml or STATE.uploads_xml:
                        response["analise"] = _reanalisar_lote_atual()
                self._send_json(response)
                return

            if route == "/api/load-sped":
                body = self._read_json()
                caminho = _limpar_caminho_digitado(body.get("caminho") or "")
                if not caminho:
                    raise ValueError("Informe o caminho do arquivo SPED (.txt).")
                sped_ctx = carregar_sped(caminho)
                with STATE.lock:
                    STATE.sped = sped_ctx
                    response = {
                        "ok": True,
                        "sped": sped_ctx.resumo_dict(),
                        "caminho_saida_sugerido": _sugerir_caminho_saida(sped_ctx.caminho),
                    }
                    if STATE.caminhos_xml or STATE.uploads_xml:
                        response["analise"] = _reanalisar_lote_atual()
                self._send_json(response)
                return

            if route == "/api/add-xml-path":
                body = self._read_json()
                caminho = _limpar_caminho_digitado(body.get("caminho") or "")
                substituir = bool(body.get("substituir", False))
                if not caminho or not Path(caminho).exists():
                    raise ValueError(f"Pasta ou arquivo não encontrado no disco: {caminho}")
                with STATE.lock:
                    if STATE.sped is None:
                        raise ValueError("Selecione primeiro o arquivo SPED (.txt) na Etapa 1.")
                    if substituir:
                        STATE.reset_xmls()
                    if caminho not in STATE.caminhos_xml:
                        STATE.caminhos_xml.append(caminho)
                    dados = _reanalisar_lote_atual()
                self._send_json({"ok": True, **dados})
                return

            if route == "/api/upload-xmls":
                ctype = self.headers.get("Content-Type") or ""
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0:
                    raise ValueError("Nenhum arquivo enviado.")
                raw_body = self.rfile.read(length)
                novos_uploads = _parse_multipart_files(ctype, raw_body)
                if not novos_uploads:
                    raise ValueError("Nenhum arquivo .xml ou .zip válido identificado na seleção.")

                replace_flag = (qs.get("replace") or ["0"])[0] == "1"
                analyze_flag = (qs.get("analyze") or ["1"])[0] == "1"

                with STATE.lock:
                    if STATE.sped is None:
                        raise ValueError("Selecione primeiro o arquivo SPED (.txt) na Etapa 1.")
                    if replace_flag:
                        STATE.uploads_xml = []
                    STATE.uploads_xml.extend(novos_uploads)
                    if analyze_flag:
                        dados = _reanalisar_lote_atual()
                    else:
                        dados = {"qtd_acumulada": len(STATE.uploads_xml)}
                self._send_json({"ok": True, **dados})
                return

            if route == "/api/analyze-current":
                with STATE.lock:
                    dados = _reanalisar_lote_atual()
                self._send_json({"ok": True, **dados})
                return

            if route == "/api/clear-xmls":
                with STATE.lock:
                    STATE.reset_xmls()
                self._send_json({"ok": True})
                return

            if route == "/api/generate":
                body = self._read_json()
                modo_bloco_e = body.get("modo_bloco_e") or "e110_e116"
                caminho_saida = _limpar_caminho_digitado(body.get("caminho_saida") or "") or None
                raw_cfgs = body.get("configs_e116") or []

                configs_map: dict[str, ConfigE116Competencia] = {}
                for item in raw_cfgs:
                    mr = (item.get("mes_ref") or "").strip()
                    if mr:
                        configs_map[mr] = ConfigE116Competencia(
                            mes_ref=mr,
                            cod_or=(item.get("cod_or") or "090").strip(),
                            dt_vcto=(item.get("dt_vcto") or "").strip(),
                            cod_rec=(item.get("cod_rec") or "").strip(),
                            txt_compl=(item.get("txt_compl") or "").strip(),
                        )

                with STATE.lock:
                    if STATE.sped is None:
                        raise ValueError("Arquivo SPED não carregado.")
                    if STATE.ultima_analise is None or not STATE.ultima_analise.get("aceitas_objs"):
                        raise ValueError("Nenhuma NF-e / NFC-e extemporânea válida carregada para injeção.")
                    resultado = injetar_extemporaneas_no_sped(
                        sped=STATE.sped,
                        notas=STATE.ultima_analise["aceitas_objs"],
                        modo_bloco_e=modo_bloco_e,
                        configs_e116=configs_map,
                        caminho_saida=caminho_saida,
                    )
                    STATE.ultimo_resultado = resultado

                self._send_json({"ok": True, "resultado": resultado})
                return

            if route == "/api/reveal-file":
                body = self._read_json()
                caminho = _limpar_caminho_digitado(body.get("caminho") or "")
                if caminho and os.path.exists(caminho):
                    subprocess.Popen(["explorer.exe", f"/select,{os.path.normpath(caminho)}"])
                    self._send_json({"ok": True})
                else:
                    raise ValueError("Arquivo não encontrado para abrir no Windows Explorer.")
                return

            self._send_json({"ok": False, "erro": f"Rota desconhecida: {route}"}, HTTPStatus.NOT_FOUND)

        except Exception as exc:
            traceback.print_exc()
            self._send_json({"ok": False, "erro": str(exc)}, HTTPStatus.BAD_REQUEST)


def iniciar_servidor(host: str = "127.0.0.1", port: int = 8765, abrir_navegador: bool = True) -> None:
    originais = sorted(BASE_DIR.glob("*Original*.txt"))
    if originais:
        try:
            STATE.sped = carregar_sped(str(originais[0]))
        except Exception:
            pass

    server = ThreadingHTTPServer((host, port), SpedInjectorHTTPHandler)
    url = f"http://{host}:{port}"
    print("=" * 72)
    print("  INJETOR DE NF-e (55) E NFC-e (65) EXTEMPORANEA (COD_SIT=01) - SPED EFD")
    print(f"  Painel local ativo em: {url}")
    print("  Pressione Ctrl+C nesta janela para encerrar quando terminar.")
    print("=" * 72)
    sys.stdout.flush()

    if abrir_navegador:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor encerrado pelo usuário.")
    finally:
        server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Interface local para injeção de NFC-e extemporânea no SPED.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="Não abre o navegador automaticamente.")
    args = parser.parse_args()
    iniciar_servidor(host=args.host, port=args.port, abrir_navegador=not args.no_browser)
