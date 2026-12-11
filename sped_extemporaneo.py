# -*- coding: utf-8 -*-
"""
Motor fiscal para injeção de NF-e (Modelo 55) e NFC-e (Modelo 65) de saída
extemporâneas (COD_SIT = 01) em arquivos SPED EFD ICMS/IPI já montados.

Regras baseadas no Guia Prático EFD-ICMS/IPI Versão 3.2.4 (Leiaute 020 / 2026):
- Registro 0150 (Bloco 0 - exclusivo para Modelo 55):
  * Reaproveita COD_PART existente no SPED pelo CNPJ/CPF (compatibilizando IE)
  * Caso o destinatário ainda não exista no 0150, cria automaticamente um novo
    registro |0150| a partir de <dest> com COD_PART sequencial após o maior
    código numérico do SPED (padrão Superus), recalculando 0990 e 9900
- Registro C100:
  * Modelo 65 (Exceção 9, COD_SIT = 01):
    - IND_OPER = 1, IND_EMIT = 0, COD_PART = vazio, COD_MOD = 65, COD_SIT = 01
    - SER com 3 posições, NUM_DOC inteiro sem zeros à esquerda
    - Campos 23 a 29 (VL_BC_ICMS_ST até VL_COFINS_ST) vazios
  * Modelo 55 Saída Emissão Própria (Exceção 2, COD_SIT = 01):
    - IND_OPER = 1, IND_EMIT = 0, COD_PART obrigatório (0150), COD_MOD = 55, COD_SIT = 01
    - SER com 3 posições (ex.: 001), NUM_DOC com 9 posições (ex.: 000019019, padrão Superus)
    - IND_PGTO extraído de <indPag> (0, 1 ou 2) e IND_FRT extraído de <modFrete> (0..4, 9)
    - Campos 23 a 29 preenchidos (0,00 para ST/IPI/PIS_ST/COFINS_ST e vPIS/vCOFINS do XML)
    - Bloqueio preventivo de tpNF=0 (entrada), finNFe 2/3 (complementar/ajuste),
      CFOP 5929/6929 (evita bitributação com NFC-e) e destaque próprio de ST/IPI/DIFAL
- Registro C190:
  * Agrupado por (CST_ICMS 3 dígitos, CFOP de saída 5xxx/6xxx/7xxx, ALIQ_ICMS)
  * Exclusão de IBS/CBS/IS em 2026 (Seção 10 do Guia Prático)
- Bloco E (E110 / E116):
  * Saídas extemporâneas (COD_SIT = 01) NÃO alteram VL_TOT_DEBITOS (campo 02)
  * Somam no campo 15 (DEB_ESP) do E110 e opcionalmente geram E116 por competência (MMAAAA)
- Bloco 1 (1601): mantido intacto (operações financeiras do período corrente)
- Bloco 9 (0990, C990, E990, 9900, 9990, 9999): recalculado integralmente e auditado
"""

from __future__ import annotations

import calendar
import datetime as dt
import io
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable

UF_TO_CUF: dict[str, str] = {
    "RO": "11", "AC": "12", "AM": "13", "RR": "14", "PA": "15", "AP": "16", "TO": "17",
    "MA": "21", "PI": "22", "CE": "23", "RN": "24", "PB": "25", "PE": "26", "AL": "27",
    "SE": "28", "BA": "29", "MG": "31", "ES": "32", "RJ": "33", "SP": "35", "PR": "41",
    "SC": "42", "RS": "43", "MS": "50", "MT": "51", "GO": "52", "DF": "53",
}

SUFIXOS_CFOP_TITULO: set[str] = {
    "000", "100", "150", "200", "250", "300", "350",
    "400", "450", "500", "550", "600", "650", "900",
}

CST_SEM_ICMS_PROPRIO: set[str] = {"02", "15", "30", "40", "41", "50", "53", "60", "61"}

TWOPLACES = Decimal("0.01")
ZERO = Decimal("0.00")


def to_dec(val: Any) -> Decimal:
    if val is None:
        return ZERO
    s = str(val).strip()
    if not s:
        return ZERO
    s = s.replace(",", ".")
    try:
        return Decimal(s).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return ZERO


def fmt_sped(val: Decimal) -> str:
    q = val.quantize(TWOPLACES, rounding=ROUND_HALF_UP)
    return f"{q:.2f}".replace(".", ",")


def fmt_brl_ui(val: Decimal) -> str:
    q = val.quantize(TWOPLACES, rounding=ROUND_HALF_UP)
    int_part, dec_part = f"{q:.2f}".split(".")
    neg = ""
    if int_part.startswith("-"):
        neg = "-"
        int_part = int_part[1:]
    rev = int_part[::-1]
    grouped = ".".join(rev[i:i + 3] for i in range(0, len(rev), 3))[::-1]
    return f"{neg}R$ {grouped},{dec_part}"


def parse_ddmmaaaa(s: str) -> dt.date:
    if len(s) != 8 or not s.isdigit():
        raise ValueError(f"Data SPED inválida: {s!r}")
    return dt.date(int(s[4:8]), int(s[2:4]), int(s[0:2]))


def calcular_dv_chave(chave43: str) -> str:
    pesos = [2, 3, 4, 5, 6, 7, 8, 9]
    soma = 0
    for idx, ch in enumerate(reversed(chave43)):
        soma += int(ch) * pesos[idx % 8]
    resto = soma % 11
    dv = 0 if resto in (0, 1) else (11 - resto)
    return str(dv)


def validar_cnpj(cnpj: str) -> bool:
    if len(cnpj) != 14 or not cnpj.isdigit() or len(set(cnpj)) == 1:
        return False
    pesos1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    pesos2 = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    s1 = sum(int(cnpj[i]) * pesos1[i] for i in range(12))
    r1 = s1 % 11
    d1 = 0 if r1 < 2 else 11 - r1
    if int(cnpj[12]) != d1:
        return False
    s2 = sum(int(cnpj[i]) * pesos2[i] for i in range(13))
    r2 = s2 % 11
    d2 = 0 if r2 < 2 else 11 - r2
    return int(cnpj[13]) == d2


def validar_cpf(cpf: str) -> bool:
    if len(cpf) != 11 or not cpf.isdigit() or len(set(cpf)) == 1:
        return False
    s1 = sum(int(cpf[i]) * (10 - i) for i in range(9))
    d1 = (s1 * 10) % 11
    if d1 == 10:
        d1 = 0
    if int(cpf[9]) != d1:
        return False
    s2 = sum(int(cpf[i]) * (11 - i) for i in range(10))
    d2 = (s2 * 10) % 11
    if d2 == 10:
        d2 = 0
    return int(cpf[10]) == d2


def formatar_cnpj(doc: str) -> str:
    if len(doc) == 14 and doc.isdigit():
        return f"{doc[:2]}.{doc[2:5]}.{doc[5:8]}/{doc[8:12]}-{doc[12:]}"
    if len(doc) == 11 and doc.isdigit():
        return f"{doc[:3]}.{doc[3:6]}.{doc[6:9]}-{doc[9:]}"
    return doc


def _limpar_texto_sped(texto: str, max_len: int) -> str:
    if not texto:
        return ""
    s = texto.replace("|", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    s = re.sub(r"\s+", " ", s).strip()
    # Garante compatibilidade estrita com ISO-8859-1 (latin-1) do arquivo SPED
    s = s.encode("latin-1", errors="ignore").decode("latin-1").strip()
    return s[:max_len].strip()


def sugerir_vencimento_ro(mes_ref: str) -> str:
    """
    Sugere data de vencimento padrão (dia 15 do mês subsequente ao MES_REF mmaaaa).
    Retorna no formato DD/MM/AAAA para edição na interface.
    """
    if len(mes_ref) != 6 or not mes_ref.isdigit():
        hoje = dt.date.today()
        return hoje.strftime("%d/%m/%Y")
    mes = int(mes_ref[:2])
    ano = int(mes_ref[2:])
    if mes == 12:
        prox_mes, prox_ano = 1, ano + 1
    else:
        prox_mes, prox_ano = mes + 1, ano
    max_dia = calendar.monthrange(prox_ano, prox_mes)[1]
    dia = min(15, max_dia)
    return f"{dia:02d}/{prox_mes:02d}/{prox_ano:04d}"


def normalizar_data_vcto(s: str) -> str:
    """Aceita DD/MM/AAAA, AAAA-MM-DD ou DDMMAAAA e devolve DDMMAAAA."""
    limpo = s.strip()
    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", limpo):
        d, m, y = limpo.split("/")
        dt.date(int(y), int(m), int(d))
        return f"{d}{m}{y}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", limpo):
        y, m, d = limpo.split("-")
        dt.date(int(y), int(m), int(d))
        return f"{d}{m}{y}"
    if re.fullmatch(r"\d{8}", limpo):
        parse_ddmmaaaa(limpo)
        return limpo
    raise ValueError(f"Data de vencimento inválida: {s!r}. Use DD/MM/AAAA.")


@dataclass
class Participante0150:
    cod_part: str
    nome: str
    cod_pais: str
    cnpj: str
    cpf: str
    ie: str
    cod_mun: str
    suframa: str
    end: str
    num: str
    compl: str
    bairro: str

    def to_sped_line(self) -> str:
        # 13 campos -> 14 pipes (Guia Prático Registro 0150 pp. 33-35)
        fields = [
            "0150",
            self.cod_part,
            self.nome,
            self.cod_pais,
            self.cnpj,
            self.cpf,
            self.ie,
            self.cod_mun,
            self.suframa,
            self.end,
            self.num,
            self.compl,
            self.bairro,
        ]
        return "|" + "|".join(fields) + "|"


@dataclass
class C190Group:
    cst_icms: str
    cfop: str
    aliq_icms: Decimal
    vl_opr: Decimal = ZERO
    vl_bc_icms: Decimal = ZERO
    vl_icms: Decimal = ZERO
    vl_bc_icms_st: Decimal = ZERO
    vl_icms_st: Decimal = ZERO
    vl_red_bc: Decimal = ZERO
    vl_ipi: Decimal = ZERO
    cod_obs: str = ""

    def to_sped_line(self) -> str:
        # 12 campos -> 13 pipes
        fields = [
            "C190",
            self.cst_icms,
            self.cfop,
            fmt_sped(self.aliq_icms),
            fmt_sped(self.vl_opr),
            fmt_sped(self.vl_bc_icms),
            fmt_sped(self.vl_icms),
            fmt_sped(self.vl_bc_icms_st),
            fmt_sped(self.vl_icms_st),
            fmt_sped(self.vl_red_bc),
            fmt_sped(self.vl_ipi),
            self.cod_obs,
        ]
        return "|" + "|".join(fields) + "|"


@dataclass
class NotaExtemporanea:
    arquivo_origem: str
    chv_nfe: str
    ser: str          # 3 dígitos (ex.: 101, 001)
    num_doc: str      # Modelo 55: 9 dígitos com zero à esq. (padrão Superus); Modelo 65: inteiro sem zero à esq.
    dt_doc: str       # ddmmaaaa
    dt_doc_iso: str   # YYYY-MM-DD
    dt_doc_br: str    # DD/MM/AAAA
    mes_ref: str      # mmaaaa
    mes_ref_br: str   # MM/AAAA
    vl_doc: Decimal
    vl_desc: Decimal
    vl_abat_nt: Decimal
    vl_merc: Decimal
    vl_frt: Decimal
    vl_seg: Decimal
    vl_out_da: Decimal
    vl_bc_icms: Decimal
    vl_icms: Decimal
    qtd_itens: int
    cod_mod: str = "65"            # '55' ou '65'
    cod_part: str = ""             # Obrigatório para Modelo 55, vazio para Modelo 65
    dest_nome: str = ""
    dest_doc_fmt: str = ""
    novo_0150: bool = False
    participante_0150: Participante0150 | None = None
    dt_e_s: str = ""               # ddmmaaaa (se vazio, usa dt_doc)
    ind_pgto: str = "2"            # 0=À vista, 1=A prazo, 2=Outros
    ind_frt: str = "9"             # 0..4 ou 9=Sem transporte
    vl_pis: Decimal = ZERO
    vl_cofins: Decimal = ZERO
    c190_list: list[C190Group] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)

    def to_c100_line(self) -> str:
        # 29 campos -> 30 pipes.
        dt_es_val = self.dt_e_s or self.dt_doc
        if self.cod_mod == "65":
            # Exceção 9 (Modelo 65): COD_PART (04) e campos 23..29 vazios.
            cod_part_val = ""
            campos_23_29 = ["", "", "", "", "", "", ""]
        else:
            # Exceção 2 (Modelo 55 Emissão Própria - padrão Superus): COD_PART (04) e campos 23..29 preenchidos.
            cod_part_val = self.cod_part
            campos_23_29 = [
                "0,00",                     # 23 VL_BC_ICMS_ST
                "0,00",                     # 24 VL_ICMS_ST
                "0,00",                     # 25 VL_IPI
                fmt_sped(self.vl_pis),      # 26 VL_PIS
                fmt_sped(self.vl_cofins),   # 27 VL_COFINS
                "0,00",                     # 28 VL_PIS_ST
                "0,00",                     # 29 VL_COFINS_ST
            ]

        fields = [
            "C100",
            "1",                          # 02 IND_OPER (1 = Saída)
            "0",                          # 03 IND_EMIT (0 = Emissão própria)
            cod_part_val,                 # 04 COD_PART
            self.cod_mod,                 # 05 COD_MOD ('55' ou '65')
            "01",                         # 06 COD_SIT (01 = Extemporâneo regular)
            self.ser,                     # 07 SER (3 posições)
            self.num_doc,                 # 08 NUM_DOC
            self.chv_nfe,                 # 09 CHV_NFE (44 dígitos)
            self.dt_doc,                  # 10 DT_DOC
            dt_es_val,                    # 11 DT_E_S
            fmt_sped(self.vl_doc),        # 12 VL_DOC
            self.ind_pgto,                # 13 IND_PGTO
            fmt_sped(self.vl_desc),       # 14 VL_DESC
            fmt_sped(self.vl_abat_nt),    # 15 VL_ABAT_NT
            fmt_sped(self.vl_merc),       # 16 VL_MERC
            self.ind_frt,                 # 17 IND_FRT
            fmt_sped(self.vl_frt),        # 18 VL_FRT
            fmt_sped(self.vl_seg),        # 19 VL_SEG
            fmt_sped(self.vl_out_da),     # 20 VL_OUT_DA
            fmt_sped(self.vl_bc_icms),    # 21 VL_BC_ICMS
            fmt_sped(self.vl_icms),       # 22 VL_ICMS
            *campos_23_29,                # 23..29
        ]
        return "|" + "|".join(fields) + "|"

    def to_sped_lines(self) -> list[str]:
        """Retorna exclusivamente as linhas do Bloco C (C100 + C190)."""
        out = [self.to_c100_line()]
        for c190 in self.c190_list:
            out.append(c190.to_sped_line())
        return out

    def to_preview_lines(self) -> list[str]:
        """Retorna preview para conferência visual (inclui |0150| quando for novo cadastro no Bloco 0)."""
        out: list[str] = []
        if self.cod_mod == "55" and self.novo_0150 and self.participante_0150 is not None:
            out.append(self.participante_0150.to_sped_line())
        out.extend(self.to_sped_lines())
        return out


# Alias retrocompatível
NfceExtemporanea = NotaExtemporanea


@dataclass
class XmlRejeitado:
    arquivo_origem: str
    categoria: str
    motivo: str
    chv_nfe: str = ""
    ser: str = ""
    num_doc: str = ""
    dt_doc_br: str = ""
    cod_mod: str = ""


@dataclass
class SpedContext:
    caminho: str
    tamanho_bytes: int
    total_linhas: int
    newline_bytes: bytes
    cod_ver: str
    cod_fin: str
    dt_ini_str: str
    dt_fin_str: str
    dt_ini: dt.date
    dt_fin: dt.date
    nome: str
    cnpj: str
    uf: str
    ie: str
    cod_mun: str
    ind_perfil: str
    total_0150: int
    max_cod_part_num: int
    participantes_0150: list[Participante0150]
    cod_parts_existentes: set[str]
    total_c100: int
    total_c100_mod55: int
    total_c100_mod65: int
    total_c100_sit01: int
    qtd_1601: int
    e110_idx: int
    e110_campos: list[str]
    vl_tot_debitos: Decimal
    vl_tot_creditos: Decimal
    vl_icms_recolher: Decimal
    vl_sld_credor_transportar: Decimal
    deb_esp_atual: Decimal
    e116_existentes: list[str]
    chaves_existentes: set[str]
    docs_proprios_existentes: set[tuple[str, int, int]]
    linhas: list[str] = field(repr=False)

    def resumo_dict(self) -> dict[str, Any]:
        return {
            "caminho": self.caminho,
            "nome_arquivo": os.path.basename(self.caminho),
            "tamanho_bytes": self.tamanho_bytes,
            "tamanho_mb": round(self.tamanho_bytes / (1024 * 1024), 2),
            "total_linhas": self.total_linhas,
            "cod_ver": self.cod_ver,
            "cod_fin": self.cod_fin,
            "dt_ini_br": self.dt_ini.strftime("%d/%m/%Y"),
            "dt_fin_br": self.dt_fin.strftime("%d/%m/%Y"),
            "nome": self.nome,
            "cnpj": self.cnpj,
            "cnpj_fmt": formatar_cnpj(self.cnpj),
            "uf": self.uf,
            "ie": self.ie,
            "ind_perfil": self.ind_perfil,
            "total_0150": self.total_0150,
            "total_c100": self.total_c100,
            "total_c100_mod55": self.total_c100_mod55,
            "total_c100_mod65": self.total_c100_mod65,
            "total_c100_sit01": self.total_c100_sit01,
            "qtd_1601": self.qtd_1601,
            "vl_tot_debitos_fmt": fmt_brl_ui(self.vl_tot_debitos),
            "vl_tot_creditos_fmt": fmt_brl_ui(self.vl_tot_creditos),
            "vl_icms_recolher": str(self.vl_icms_recolher),
            "vl_icms_recolher_fmt": fmt_brl_ui(self.vl_icms_recolher),
            "vl_sld_credor_fmt": fmt_brl_ui(self.vl_sld_credor_transportar),
            "deb_esp_atual": str(self.deb_esp_atual),
            "deb_esp_atual_fmt": fmt_brl_ui(self.deb_esp_atual),
            "qtd_e116_existentes": len(self.e116_existentes),
        }


def carregar_sped(caminho_sped: str) -> SpedContext:
    limpo = caminho_sped.strip().strip('"').strip("'")
    p = Path(limpo)
    if not p.is_file():
        raise FileNotFoundError(f"Arquivo SPED não encontrado: {limpo}")
    return carregar_sped_bytes(p.read_bytes(), str(p.resolve()))


def carregar_sped_bytes(raw: bytes, caminho_referencia: str) -> SpedContext:
    newline_bytes = b"\r\n" if b"\r\n" in raw[:4096] else b"\n"
    # latin-1 preserva 100% dos bytes originais (mapeamento bijetivo 0x00..0xFF)
    texto = raw.decode("latin-1")
    linhas = [ln for ln in texto.splitlines() if ln.strip()]

    if not linhas or not linhas[0].startswith("|0000|"):
        raise ValueError("O arquivo selecionado não inicia com um registro |0000| válido do SPED ICMS/IPI.")

    p0 = linhas[0].split("|")
    if len(p0) < 16:
        raise ValueError("Registro |0000| incompleto ou fora do padrão EFD ICMS/IPI.")

    cod_ver = p0[2]
    cod_fin = p0[3]
    dt_ini_str = p0[4]
    dt_fin_str = p0[5]
    dt_ini = parse_ddmmaaaa(dt_ini_str)
    dt_fin = parse_ddmmaaaa(dt_fin_str)
    nome = p0[6]
    cnpj = p0[7].strip()
    uf = p0[9].strip().upper()
    ie = p0[10].strip()
    cod_mun = p0[11].strip()
    ind_perfil = p0[14].strip()

    participantes_0150: list[Participante0150] = []
    cod_parts_existentes: set[str] = set()
    max_cod_part_num = 0

    chaves_existentes: set[str] = set()
    docs_proprios_existentes: set[tuple[str, int, int]] = set()
    total_c100 = 0
    total_c100_mod55 = 0
    total_c100_mod65 = 0
    total_c100_sit01 = 0
    qtd_1601 = 0
    e110_idx = -1
    e110_campos: list[str] = []
    e116_existentes: list[str] = []

    for idx, ln in enumerate(linhas):
        if not ln.startswith("|"):
            continue
        sep2 = ln.find("|", 1)
        if sep2 == -1:
            continue
        reg = ln[1:sep2]
        if reg == "0150":
            parts = ln.split("|")
            if len(parts) >= 14:
                cp = parts[2].strip()
                cod_parts_existentes.add(cp)
                if cp.isdigit():
                    val_cp = int(cp)
                    if val_cp > max_cod_part_num:
                        max_cod_part_num = val_cp
                participantes_0150.append(
                    Participante0150(
                        cod_part=cp,
                        nome=parts[3].strip(),
                        cod_pais=parts[4].strip(),
                        cnpj=parts[5].strip(),
                        cpf=parts[6].strip(),
                        ie=parts[7].strip(),
                        cod_mun=parts[8].strip(),
                        suframa=parts[9].strip(),
                        end=parts[10].strip(),
                        num=parts[11].strip(),
                        compl=parts[12].strip(),
                        bairro=parts[13].strip(),
                    )
                )
        elif reg == "C100":
            total_c100 += 1
            parts = ln.split("|")
            if len(parts) > 10:
                ind_emit = parts[3]
                cod_mod = parts[5]
                cod_sit = parts[6]
                ser = parts[7]
                num_doc = parts[8]
                chv = parts[9].strip()
                if cod_mod == "55":
                    total_c100_mod55 += 1
                elif cod_mod == "65":
                    total_c100_mod65 += 1
                if cod_sit == "01":
                    total_c100_sit01 += 1
                if chv:
                    chaves_existentes.add(chv)
                if ind_emit == "0" and num_doc.isdigit():
                    ser_int = int(ser) if ser.isdigit() else 0
                    docs_proprios_existentes.add((cod_mod, ser_int, int(num_doc)))
        elif reg == "E110":
            e110_idx = idx
            e110_campos = ln.split("|")
        elif reg == "E116":
            e116_existentes.append(ln)
        elif reg == "1601":
            qtd_1601 += 1

    if e110_idx == -1 or len(e110_campos) < 17:
        raise ValueError("Registro |E110| (Apuração do ICMS) não encontrado ou inválido no arquivo SPED.")

    vl_tot_debitos = to_dec(e110_campos[2])
    vl_tot_creditos = to_dec(e110_campos[6])
    vl_icms_recolher = to_dec(e110_campos[13])
    vl_sld_credor_transportar = to_dec(e110_campos[14])
    deb_esp_atual = to_dec(e110_campos[15])

    return SpedContext(
        caminho=str(Path(caminho_referencia).resolve()),
        tamanho_bytes=len(raw),
        total_linhas=len(linhas),
        newline_bytes=newline_bytes,
        cod_ver=cod_ver,
        cod_fin=cod_fin,
        dt_ini_str=dt_ini_str,
        dt_fin_str=dt_fin_str,
        dt_ini=dt_ini,
        dt_fin=dt_fin,
        nome=nome,
        cnpj=cnpj,
        uf=uf,
        ie=ie,
        cod_mun=cod_mun,
        ind_perfil=ind_perfil,
        total_0150=len(participantes_0150),
        max_cod_part_num=max_cod_part_num,
        participantes_0150=participantes_0150,
        cod_parts_existentes=cod_parts_existentes,
        total_c100=total_c100,
        total_c100_mod55=total_c100_mod55,
        total_c100_mod65=total_c100_mod65,
        total_c100_sit01=total_c100_sit01,
        qtd_1601=qtd_1601,
        e110_idx=e110_idx,
        e110_campos=e110_campos,
        vl_tot_debitos=vl_tot_debitos,
        vl_tot_creditos=vl_tot_creditos,
        vl_icms_recolher=vl_icms_recolher,
        vl_sld_credor_transportar=vl_sld_credor_transportar,
        deb_esp_atual=deb_esp_atual,
        e116_existentes=e116_existentes,
        chaves_existentes=chaves_existentes,
        docs_proprios_existentes=docs_proprios_existentes,
        linhas=linhas,
    )


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _find_child(elem: ET.Element | None, name: str) -> ET.Element | None:
    if elem is None:
        return None
    for ch in elem:
        if _strip_ns(ch.tag) == name:
            return ch
    return None


def _find_text(elem: ET.Element | None, *path: str) -> str:
    cur = elem
    for p in path:
        cur = _find_child(cur, p)
        if cur is None:
            return ""
    return (cur.text or "").strip()


def _iter_xml_payloads_from_paths(caminhos: Iterable[str]) -> list[tuple[str, bytes]]:
    payloads: list[tuple[str, bytes]] = []
    vistos_arquivos: set[str] = set()

    for cam in caminhos:
        p = Path(cam)
        if not p.exists():
            continue
        if p.is_dir():
            for root_dir, _, files in os.walk(p):
                for fn in sorted(files):
                    fp = Path(root_dir) / fn
                    low = fn.lower()
                    full_str = str(fp.resolve())
                    if full_str in vistos_arquivos:
                        continue
                    if low.endswith(".xml"):
                        vistos_arquivos.add(full_str)
                        payloads.append((str(fp.relative_to(p)), fp.read_bytes()))
                    elif low.endswith(".zip"):
                        vistos_arquivos.add(full_str)
                        payloads.extend(_extract_zip_xmls(fp.name, fp.read_bytes()))
        elif p.is_file():
            full_str = str(p.resolve())
            if full_str in vistos_arquivos:
                continue
            vistos_arquivos.add(full_str)
            low = p.name.lower()
            if low.endswith(".xml"):
                payloads.append((p.name, p.read_bytes()))
            elif low.endswith(".zip"):
                payloads.extend(_extract_zip_xmls(p.name, p.read_bytes()))
    return payloads


def _extract_zip_xmls(zip_label: str, raw_zip: bytes) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            for info in sorted(zf.infolist(), key=lambda x: x.filename):
                if info.is_dir():
                    continue
                low = info.filename.lower()
                if low.endswith(".xml"):
                    out.append((f"{zip_label}/{info.filename}", zf.read(info.filename)))
    except zipfile.BadZipFile:
        out.append((zip_label, b"INVALID_ZIP"))
    return out


def _detectar_cancelamentos_no_lote(payloads: list[tuple[str, bytes]]) -> set[str]:
    canceladas: set[str] = set()
    for _, raw in payloads:
        if raw == b"INVALID_ZIP":
            continue
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            continue
        rtag = _strip_ns(root.tag)
        if rtag not in ("procEventoNFe", "evento", "retEnvEvento"):
            continue
        for el in root.iter():
            if _strip_ns(el.tag) == "infEvento":
                tp_ev = _find_text(el, "tpEvento")
                ch_nfe = _find_text(el, "chNFe")
                if tp_ev in ("110111", "110112") and len(ch_nfe) == 44:
                    canceladas.add(ch_nfe)
    return canceladas


def _ie_equivalente(ie1: str, ie2: str) -> bool:
    a = ie1.strip().lstrip("0").upper()
    b = ie2.strip().lstrip("0").upper()
    return a == b


def _resolver_participante_mod55(
    dest_el: ET.Element | None,
     emit_el: ET.Element | None,
    sped_cnpj: str,
    catalogo_0150: list[Participante0150],
    cod_parts_usados: set[str],
    prox_num_container: list[int],
) -> tuple[Participante0150 | None, bool, str, str, str | None]:
    """
    Resolve ou cadastra o participante 0150 para NF-e Modelo 55 (Saída):
    Retorna (participante, eh_novo_0150, dest_nome_ui, dest_doc_fmt_ui, erro_msg).
    """
    alvo_el = dest_el if dest_el is not None else emit_el
    if alvo_el is None:
        return None, False, "", "", "Tag <dest> (destinatário) ausente na NF-e Modelo 55."

    ender = _find_child(alvo_el, "enderDest") or _find_child(alvo_el, "enderEmit")
    cnpj_dest = re.sub(r"\D", "", _find_text(alvo_el, "CNPJ"))
    cpf_dest = re.sub(r"\D", "", _find_text(alvo_el, "CPF"))
    id_estr = _find_text(alvo_el, "idEstrangeiro").strip()
    uf_dest = _find_text(ender, "UF").strip().upper()
    cpais_raw = re.sub(r"\D", "", _find_text(ender, "cPais")) or "1058"

    eh_exterior = (uf_dest == "EX") or bool(id_estr and not cnpj_dest and not cpf_dest) or (cpais_raw.lstrip("0") != "1058")
    cod_pais = "1058" if not eh_exterior else (cpais_raw.lstrip("0") or "1058")

    nome = _limpar_texto_sped(_find_text(alvo_el, "xNome"), 100)
    if not nome:
        return None, False, "", "", "Nome do destinatário (<xNome>) ausente ou inválido na NF-e Modelo 55."

    ind_ie_dest = _find_text(alvo_el, "indIEDest").strip()
    ie_bruta = re.sub(r"[^0-9A-Za-z]", "", _find_text(alvo_el, "IE").strip())
    if eh_exterior or ind_ie_dest in ("2", "9") or ie_bruta.upper().startswith("ISENT"):
        ie_limpa = ""
    else:
        ie_limpa = ie_bruta[:14]

    if not eh_exterior:
        if cnpj_dest:
            if not validar_cnpj(cnpj_dest):
                return None, False, nome, cnpj_dest, f"CNPJ do destinatário inválido no XML ({cnpj_dest!r})."
            cpf_dest = ""
            doc_fmt = formatar_cnpj(cnpj_dest)
        elif cpf_dest:
            if not validar_cpf(cpf_dest):
                return None, False, nome, cpf_dest, f"CPF do destinatário inválido no XML ({cpf_dest!r})."
            doc_fmt = formatar_cnpj(cpf_dest)
        else:
            return None, False, nome, "", "Destinatário nacional sem CNPJ ou CPF válido para o Registro 0150."

        cod_mun = re.sub(r"\D", "", _find_text(ender, "cMun"))
        if len(cod_mun) != 7:
            return None, False, nome, doc_fmt, f"Código IBGE do município do destinatário inválido ({cod_mun!r})."
    else:
        cnpj_dest = ""
        cpf_dest = ""
        ie_limpa = ""
        cod_mun = "9999999"
        doc_fmt = f"EXTERIOR ({cod_pais})"

    # 1. Tenta reaproveitar participante já existente no 0150 (SPED original ou já criado neste lote)
    candidato: Participante0150 | None = None
    if not eh_exterior and cnpj_dest:
        mesmos_cnpj = [p for p in catalogo_0150 if p.cnpj == cnpj_dest]
        # Prioriza match exato de IE (Guia Prático p. 35: mudança de IE exige participante distinto)
        for p in reversed(mesmos_cnpj):
            if _ie_equivalente(p.ie, ie_limpa):
                candidato = p
                break
        if candidato is None:
            for p in reversed(mesmos_cnpj):
                if not p.ie or not ie_limpa:
                    candidato = p
                    break
        # Caso especial: nota emitida para o próprio CNPJ do SPED (ex.: CFOP 5927)
        if candidato is None and cnpj_dest == sped_cnpj and mesmos_cnpj:
            candidato = mesmos_cnpj[0]
    elif not eh_exterior and cpf_dest:
        mesmos_cpf = [p for p in catalogo_0150 if p.cpf == cpf_dest]
        for p in reversed(mesmos_cpf):
            if _ie_equivalente(p.ie, ie_limpa):
                candidato = p
                break
        if candidato is None and mesmos_cpf:
            candidato = mesmos_cpf[-1]
    else:
        for p in reversed(catalogo_0150):
            if p.cod_pais.lstrip("0") == cod_pais.lstrip("0") and p.nome.upper() == nome.upper():
                candidato = p
                break

    if candidato is not None:
        return candidato, False, candidato.nome or nome, doc_fmt, None

    # 2. Cria novo participante 0150 com código sequencial após o maior COD_PART numérico do SPED (padrão Superus)
    suframa_raw = re.sub(r"[^0-9A-Za-z]", "", _find_text(alvo_el, "ISUF"))
    # Só preenche SUFRAMA se tiver 9 dígitos numéricos válidos (PVA valida DV do SUFRAMA se informado)
    suframa = ""
    end = _limpar_texto_sped(_find_text(ender, "xLgr"), 60) or "SEM ENDERECO"
    num = _limpar_texto_sped(_find_text(ender, "nro"), 10) or "S/N"
    compl = _limpar_texto_sped(_find_text(ender, "xCpl"), 60)
    bairro = _limpar_texto_sped(_find_text(ender, "xBairro"), 60) or "CENTRO"

    prox = prox_num_container[0] + 1
    while str(prox) in cod_parts_usados:
        prox += 1
    prox_num_container[0] = prox
    novo_cod = str(prox)
    cod_parts_usados.add(novo_cod)

    novo_part = Participante0150(
        cod_part=novo_cod,
        nome=nome,
        cod_pais=cod_pais,
        cnpj=cnpj_dest,
        cpf=cpf_dest,
        ie=ie_limpa,
        cod_mun=cod_mun,
        suframa=suframa,
        end=end,
        num=num,
        compl=compl,
        bairro=bairro,
    )
    catalogo_0150.append(novo_part)
    return novo_part, True, nome, doc_fmt, None


def _extrair_ind_pgto_e_frt(inf_nfe: ET.Element, mod: str) -> tuple[str, str]:
    if mod == "65":
        return "2", "9"
    # IND_FRT (Campo 17): valores válidos a partir de 2018: 0, 1, 2, 3, 4, 9
    transp = _find_child(inf_nfe, "transp")
    mod_frete = _find_text(transp, "modFrete")
    ind_frt = mod_frete if mod_frete in ("0", "1", "2", "3", "4", "9") else "9"

    # IND_PGTO (Campo 13): 0 = À vista, 1 = A prazo, 2 = Outros
    pag = _find_child(inf_nfe, "pag")
    ind_pgto = "2"
    if pag is not None:
        for ch in pag:
            if _strip_ns(ch.tag) == "detPag":
                ip = _find_text(ch, "indPag")
                tpag = _find_text(ch, "tPag")
                if tpag == "90":
                    ind_pgto = "2"
                    break
                if ip in ("0", "1"):
                    ind_pgto = ip
                    break
    return ind_pgto, ind_frt


def analisar_xmls_para_sped(
    sped: SpedContext,
    caminhos: list[str] | None = None,
    uploads: list[tuple[str, bytes]] | None = None,
) -> dict[str, Any]:
    payloads: list[tuple[str, bytes]] = []
    if caminhos:
        payloads.extend(_iter_xml_payloads_from_paths(caminhos))
    if uploads:
        for fname, content in uploads:
            if fname.lower().endswith(".zip"):
                payloads.extend(_extract_zip_xmls(fname, content))
            else:
                payloads.append((fname, content))

    chaves_canceladas_lote = _detectar_cancelamentos_no_lote(payloads)

    aceitas: list[NotaExtemporanea] = []
    rejeitadas: list[XmlRejeitado] = []
    chaves_vistas_lote: set[str] = set()
    docs_vistos_lote: set[tuple[str, int, int]] = set()

    # Catálogo dinâmico de participantes 0150 (inicia com os do SPED original e acumula novos sem duplicar)
    catalogo_0150: list[Participante0150] = list(sped.participantes_0150)
    cod_parts_usados: set[str] = set(sped.cod_parts_existentes)
    prox_cod_part_num: list[int] = [max(sped.max_cod_part_num, 1)]
    novos_0150_por_cod: dict[str, Participante0150] = {}

    cuf_esperado = UF_TO_CUF.get(sped.uf, "")

    for origem, raw in payloads:
        if raw == b"INVALID_ZIP":
            rejeitadas.append(XmlRejeitado(origem, "erro", "Arquivo ZIP corrompido ou inválido."))
            continue

        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            rejeitadas.append(XmlRejeitado(origem, "erro", f"XML malformado: {exc}"))
            continue

        rtag = _strip_ns(root.tag)
        if rtag in ("procEventoNFe", "evento", "retEnvEvento", "inutNFe", "procInutNFe", "retInutNFe"):
            rejeitadas.append(
                XmlRejeitado(
                    origem,
                    "evento",
                    f"Arquivo de evento/inutilização ({rtag}) ignorado automaticamente.",
                )
            )
            continue

        if rtag == "nfeProc":
            nfe_el = _find_child(root, "NFe")
            prot_el = _find_child(root, "protNFe")
        elif rtag == "NFe":
            nfe_el = root
            prot_el = None
        else:
            rejeitadas.append(
                XmlRejeitado(origem, "erro", f"Estrutura XML não reconhecida (<{rtag}>).")
            )
            continue

        inf_nfe = _find_child(nfe_el, "infNFe")
        if inf_nfe is None:
            rejeitadas.append(XmlRejeitado(origem, "erro", "Tag <infNFe> ausente no XML."))
            continue

        ide = _find_child(inf_nfe, "ide")
        emit = _find_child(inf_nfe, "emit")
        dest = _find_child(inf_nfe, "dest")
        total_el = _find_child(inf_nfe, "total")
        icms_tot = _find_child(total_el, "ICMSTot")

        inf_prot = _find_child(prot_el, "infProt") if prot_el is not None else None
        chv_prot = _find_text(inf_prot, "chNFe")
        cstat = _find_text(inf_prot, "cStat")
        xmotivo = _find_text(inf_prot, "xMotivo")

        id_attr = (inf_nfe.attrib.get("Id") or "").strip()
        chv_id = id_attr[3:] if id_attr.upper().startswith("NFE") else id_attr
        chv_nfe = chv_prot or chv_id

        mod = _find_text(ide, "mod")
        ser_raw = _find_text(ide, "serie")
        nnf_raw = _find_text(ide, "nNF")
        dhemi_raw = _find_text(ide, "dhEmi") or _find_text(ide, "dEmi")
        dt_br_preview = ""
        if len(dhemi_raw) >= 10 and re.match(r"\d{4}-\d{2}-\d{2}", dhemi_raw[:10]):
            y_s, m_s, d_s = dhemi_raw[:10].split("-")
            dt_br_preview = f"{d_s}/{m_s}/{y_s}"

        # 1. Verifica protocolo de autorização / cancelamento
        if chv_nfe in chaves_canceladas_lote:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "cancelada",
                    "Nota possui XML de evento de cancelamento no mesmo lote.",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        if cstat and cstat not in ("100", "150"):
            rejeitadas.append(
                XmlRejeitado(
                    origem, "cancelada",
                    f"Protocolo não autorizado (cStat={cstat}: {xmotivo or 'sem autorização'}).",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        # 2. Ambiente de produção (tpAmb = 1)
        tp_amb = _find_text(ide, "tpAmb")
        if tp_amb == "2":
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro",
                    "Nota emitida em ambiente de Homologação (tpAmb=2 - sem valor fiscal).",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        # 3. Modelos aceitos: 55 (NF-e) e 65 (NFC-e)
        if mod not in ("55", "65"):
            rejeitadas.append(
                XmlRejeitado(
                    origem, "modelo",
                    f"Modelo do documento é {mod or 'vazio'} (esta rotina aceita apenas Modelos 55 e 65).",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        # 4. CNPJ do emitente == CNPJ do 0000 (Emissão Própria)
        cnpj_emit = _find_text(emit, "CNPJ")
        if cnpj_emit != sped.cnpj:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "outro_cnpj",
                    f"CNPJ do emitente ({formatar_cnpj(cnpj_emit)}) difere do CNPJ do SPED ({formatar_cnpj(sped.cnpj)}).",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        # 4b. Apenas operações de Saída (tpNF = 1) e finalidade regular/devolução (finNFe in 1, 4)
        tp_nf = _find_text(ide, "tpNF") or "1"
        if tp_nf != "1":
            rejeitadas.append(
                XmlRejeitado(
                    origem, "operacao_entrada",
                    f"NF-e Modelo {mod} é de Entrada (tpNF={tp_nf}) — esta rotina injeta apenas saídas extemporâneas (tpNF=1).",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        fin_nfe = _find_text(ide, "finNFe") or "1"
        if fin_nfe in ("2", "3"):
            desc_fin = "Complementar (exige COD_SIT=07)" if fin_nfe == "2" else "de Ajuste"
            rejeitadas.append(
                XmlRejeitado(
                    origem, "tributo_especial",
                    f"NF-e {desc_fin} (finNFe={fin_nfe}) — bloqueada para tratamento fiscal específico.",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        # 5. Validação completa da chave de acesso (44 dígitos + DV Mod-11 + Modelo + Série + Número + UF)
        if len(chv_nfe) != 44 or not chv_nfe.isdigit():
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro",
                    f"Chave de acesso inválida ({chv_nfe!r}) — deve conter 44 dígitos numéricos.",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        dv_calc = calcular_dv_chave(chv_nfe[:43])
        if chv_nfe[43] != dv_calc:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro",
                    f"Dígito verificador da chave inválido (informado {chv_nfe[43]}, esperado {dv_calc}).",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        if cuf_esperado and chv_nfe[:2] != cuf_esperado:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro",
                    f"UF da chave ({chv_nfe[:2]}) incompatível com a UF do SPED ({sped.uf}={cuf_esperado}).",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        if not ser_raw.isdigit() or not nnf_raw.isdigit() or int(nnf_raw) <= 0 or int(nnf_raw) > 999999999:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro",
                    f"Série ({ser_raw!r}) ou Número ({nnf_raw!r}) inválidos no XML.",
                    chv_nfe, ser_raw, nnf_raw, dt_br_preview, mod,
                )
            )
            continue

        ser_int = int(ser_raw)
        num_int = int(nnf_raw)
        ser_fmt = f"{ser_int:03d}"  # Guia Prático C100 Campo 07: 3 posições obrigatórias para modelos 55 e 65
        # Padrão Superus: Modelo 55 usa 9 dígitos com zeros à esquerda (000019019); Modelo 65 usa inteiro (224614)
        num_fmt = f"{num_int:09d}" if mod == "55" else str(num_int)

        if (
            int(chv_nfe[22:25]) != ser_int
            or int(chv_nfe[25:34]) != num_int
            or chv_nfe[6:20] != sped.cnpj
            or chv_nfe[20:22] != mod
        ):
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro",
                    "Inconsistência entre CNPJ/Modelo/Série/Número da tag <ide> e os dígitos da Chave de Acesso.",
                    chv_nfe, ser_fmt, num_fmt, dt_br_preview, mod,
                )
            )
            continue

        # 6. Duplicidade contra o SPED original e dentro do próprio lote
        nome_mod = "NF-e (Mod. 55)" if mod == "55" else "NFC-e (Mod. 65)"
        if chv_nfe in sped.chaves_existentes or (mod, ser_int, num_int) in sped.docs_proprios_existentes:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "duplicada_sped",
                    f"{nome_mod} já escriturada no arquivo SPED original (chave ou série/número existente).",
                    chv_nfe, ser_fmt, num_fmt, dt_br_preview, mod,
                )
            )
            continue

        if chv_nfe in chaves_vistas_lote or (mod, ser_int, num_int) in docs_vistos_lote:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "duplicada_lote",
                    "XML duplicado dentro do próprio lote selecionado (mantida apenas a 1ª ocorrência).",
                    chv_nfe, ser_fmt, num_fmt, dt_br_preview, mod,
                )
            )
            continue

        # 7. Data de emissão — regra estrita de escrituração extemporânea (COD_SIT = 01 => DT_DOC < DT_INI)
        if len(dhemi_raw) < 10 or not re.match(r"\d{4}-\d{2}-\d{2}", dhemi_raw[:10]):
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro",
                    f"Data de emissão (<dhEmi>) inválida ou ausente: {dhemi_raw!r}.",
                    chv_nfe, ser_fmt, num_fmt, dt_br_preview, mod,
                )
            )
            continue

        try:
            y_i, m_i, d_i = (int(x) for x in dhemi_raw[:10].split("-"))
            dt_doc_date = dt.date(y_i, m_i, d_i)
        except ValueError:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro",
                    f"Data de emissão inexistente no calendário: {dhemi_raw[:10]}.",
                    chv_nfe, ser_fmt, num_fmt, dt_br_preview, mod,
                )
            )
            continue

        dt_doc_sped = f"{d_i:02d}{m_i:02d}{y_i:04d}"
        dt_doc_iso = f"{y_i:04d}-{m_i:02d}-{d_i:02d}"
        dt_doc_br = f"{d_i:02d}/{m_i:02d}/{y_i:04d}"
        mes_ref = f"{m_i:02d}{y_i:04d}"
        mes_ref_br = f"{m_i:02d}/{y_i:04d}"

        if dt_doc_date >= sped.dt_ini:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "periodo_atual",
                    f"Emissão em {dt_doc_br} não é extemporânea: COD_SIT=01 exige data anterior a {sped.dt_ini.strftime('%d/%m/%Y')} (DT_INI do SPED).",
                    chv_nfe, ser_fmt, num_fmt, dt_doc_br, mod,
                )
            )
            continue

        # Data de saída (DT_E_S): no PVA deve ser >= DT_DOC e <= DT_FIN do 0000
        dt_es_sped = dt_doc_sped
        dhsaient_raw = _find_text(ide, "dhSaiEnt") or _find_text(ide, "dSaiEnt")
        if mod == "55" and len(dhsaient_raw) >= 10 and re.match(r"\d{4}-\d{2}-\d{2}", dhsaient_raw[:10]):
            try:
                ys, ms, ds = (int(x) for x in dhsaient_raw[:10].split("-"))
                dt_sai = dt.date(ys, ms, ds)
                if dt_doc_date <= dt_sai <= sped.dt_fin:
                    dt_es_sped = f"{ds:02d}{ms:02d}{ys:04d}"
            except ValueError:
                pass

        # 8. Extração dos totais (<ICMSTot>) e travas de tributos especiais (ICMS-ST próprio, IPI, DIFAL)
        if icms_tot is None:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro", "Grupo <ICMSTot> ausente no XML.",
                    chv_nfe, ser_fmt, num_fmt, dt_doc_br, mod,
                )
            )
            continue

        vl_nf_tot = to_dec(_find_text(icms_tot, "vNF"))
        vl_prod_tot = to_dec(_find_text(icms_tot, "vProd"))
        vl_desc_tot = to_dec(_find_text(icms_tot, "vDesc"))
        vl_icms_deson_tot = to_dec(_find_text(icms_tot, "vICMSDeson"))
        vl_frt_tot = to_dec(_find_text(icms_tot, "vFrete"))
        vl_seg_tot = to_dec(_find_text(icms_tot, "vSeg"))
        vl_out_tot = to_dec(_find_text(icms_tot, "vOutro"))
        vl_bc_st_tot = to_dec(_find_text(icms_tot, "vBCST"))
        vl_st_tot = to_dec(_find_text(icms_tot, "vST"))
        vl_fcp_st_tot = to_dec(_find_text(icms_tot, "vFCPST"))
        vl_ipi_tot = to_dec(_find_text(icms_tot, "vIPI"))
        vl_ipi_devol_tot = to_dec(_find_text(icms_tot, "vIPIDevol"))
        vl_difal_dest_tot = to_dec(_find_text(icms_tot, "vICMSUFDest"))
        vl_fcp_uf_dest_tot = to_dec(_find_text(icms_tot, "vFCPUFDest"))
        vl_difal_rem_tot = to_dec(_find_text(icms_tot, "vICMSUFRemet"))
        vl_pis_tot = to_dec(_find_text(icms_tot, "vPIS"))
        vl_cofins_tot = to_dec(_find_text(icms_tot, "vCOFINS"))

        if vl_st_tot > ZERO or vl_bc_st_tot > ZERO or vl_fcp_st_tot > ZERO:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "tributo_especial",
                    f"Nota possui destaque próprio de ICMS-ST (vST={fmt_sped(vl_st_tot + vl_fcp_st_tot)}) — exige apuração no Bloco E200.",
                    chv_nfe, ser_fmt, num_fmt, dt_doc_br, mod,
                )
            )
            continue

        if vl_ipi_tot > ZERO or vl_ipi_devol_tot > ZERO:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "tributo_especial",
                    f"Nota possui destaque de IPI/IPI Devolvido ({fmt_sped(vl_ipi_tot + vl_ipi_devol_tot)}) — exige apuração/ajuste específico.",
                    chv_nfe, ser_fmt, num_fmt, dt_doc_br, mod,
                )
            )
            continue

        if vl_difal_dest_tot > ZERO or vl_fcp_uf_dest_tot > ZERO or vl_difal_rem_tot > ZERO:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "tributo_especial",
                    "Nota possui destaque de DIFAL/FCP Interestadual EC 87/15 — exige C101 e Bloco E300.",
                    chv_nfe, ser_fmt, num_fmt, dt_doc_br, mod,
                )
            )
            continue

        # Verifica se vICMSDeson foi efetivamente abatido do vNF
        formula_sem_deson = vl_prod_tot - vl_desc_tot + vl_frt_tot + vl_seg_tot + vl_out_tot + vl_st_tot + vl_ipi_tot
        deson_abatida_no_vnf = (
            vl_icms_deson_tot > ZERO
            and abs((formula_sem_deson - vl_icms_deson_tot) - vl_nf_tot) <= Decimal("0.02")
        )
        vl_abat_nt_tot = vl_icms_deson_tot if deson_abatida_no_vnf else ZERO

        dets = [ch for ch in inf_nfe if _strip_ns(ch.tag) == "det"]
        if not dets:
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro", f"{nome_mod} sem itens (<det>) no XML.",
                    chv_nfe, ser_fmt, num_fmt, dt_doc_br, mod,
                )
            )
            continue

        grupos_c190: dict[tuple[str, str, Decimal], C190Group] = {}
        erro_item: str | None = None
        cat_erro_item = "erro"
        avisos_nota: list[str] = []

        for idx_det, det in enumerate(dets, start=1):
            prod = _find_child(det, "prod")
            imposto = _find_child(det, "imposto")
            if prod is None or imposto is None:
                erro_item = f"Item {idx_det} sem tag <prod> ou <imposto>."
                break

            cfop = _find_text(prod, "CFOP")
            if cfop in ("5929", "6929"):
                cat_erro_item = "cfop_5929"
                erro_item = (
                    f"Item {idx_det} possui CFOP {cfop} (nota emitida em referência a NFC-e/Cupom Fiscal) — "
                    "bloqueada para evitar bitributação do ICMS."
                )
                break

            if mod == "65":
                cfop_ok = len(cfop) == 4 and cfop.isdigit() and cfop[0] == "5" and cfop[1:] not in SUFIXOS_CFOP_TITULO
                if not cfop_ok:
                    erro_item = (
                        f"Item {idx_det} com CFOP inválido para NFC-e ({cfop!r}) — "
                        "Guia Prático exige CFOP de 4 dígitos iniciado por 5."
                    )
                    break
            else:
                cfop_ok = (
                    len(cfop) == 4
                    and cfop.isdigit()
                    and cfop[0] in ("5", "6", "7")
                    and cfop[1:] not in SUFIXOS_CFOP_TITULO
                )
                if not cfop_ok:
                    erro_item = (
                        f"Item {idx_det} com CFOP inválido para NF-e de Saída ({cfop!r}) — "
                        "esperado CFOP de 4 dígitos iniciado por 5, 6 ou 7."
                    )
                    break

            # Checagem defensiva em nível de item para ST próprio / IPI / DIFAL
            icms_uf_dest_el = _find_child(imposto, "ICMSUFDest")
            if icms_uf_dest_el is not None:
                if (
                    to_dec(_find_text(icms_uf_dest_el, "vICMSUFDest")) > ZERO
                    or to_dec(_find_text(icms_uf_dest_el, "vFCPUFDest")) > ZERO
                ):
                    cat_erro_item = "tributo_especial"
                    erro_item = f"Item {idx_det} possui DIFAL/FCP EC 87/15 (<ICMSUFDest>) destacado."
                    break

            ipi_el = _find_child(imposto, "IPI")
            ipi_trib = _find_child(ipi_el, "IPITrib")
            if ipi_trib is not None and to_dec(_find_text(ipi_trib, "vIPI")) > ZERO:
                cat_erro_item = "tributo_especial"
                erro_item = f"Item {idx_det} possui IPI tributado (<vIPI>) destacado."
                break

            v_prod = to_dec(_find_text(prod, "vProd"))
            v_desc = to_dec(_find_text(prod, "vDesc"))
            v_frete = to_dec(_find_text(prod, "vFrete"))
            v_seg = to_dec(_find_text(prod, "vSeg"))
            v_outro = to_dec(_find_text(prod, "vOutro"))

            icms_container = _find_child(imposto, "ICMS")
            icms_leaf = next(iter(icms_container), None) if icms_container is not None else None
            if icms_leaf is None:
                erro_item = f"Item {idx_det} sem grupo de tributação <ICMS>."
                break

            if (
                to_dec(_find_text(icms_leaf, "vICMSST")) > ZERO
                or to_dec(_find_text(icms_leaf, "vFCPST")) > ZERO
            ):
                cat_erro_item = "tributo_especial"
                erro_item = f"Item {idx_det} possui destaque próprio de ICMS-ST (<vICMSST>)."
                break

            orig = _find_text(icms_leaf, "orig") or "0"
            cst_2 = _find_text(icms_leaf, "CST")
            csosn = _find_text(icms_leaf, "CSOSN")

            if not cst_2 and csosn:
                erro_item = (
                    f"Item {idx_det} utiliza CSOSN ({csosn}) do Simples Nacional, "
                    "incompatível com apuração Regime Normal (Perfil B)."
                )
                break

            if len(orig) != 1 or not orig.isdigit() or len(cst_2) != 2 or not cst_2.isdigit():
                erro_item = f"Item {idx_det} com origem/CST inválido (orig={orig!r}, CST={cst_2!r})."
                break

            cst_3 = f"{orig}{cst_2}"

            p_icms = to_dec(_find_text(icms_leaf, "pICMS"))
            v_bc = to_dec(_find_text(icms_leaf, "vBC"))
            v_icms = to_dec(_find_text(icms_leaf, "vICMS"))
            v_fcp = to_dec(_find_text(icms_leaf, "vFCP"))
            p_fcp = to_dec(_find_text(icms_leaf, "pFCP"))
            v_icms_deson_item = to_dec(_find_text(icms_leaf, "vICMSDeson"))
            ind_deduz = _find_text(icms_leaf, "indDeduzDeson")

            if v_fcp > ZERO:
                v_icms += v_fcp
                if p_fcp > ZERO and p_icms > ZERO:
                    p_icms += p_fcp

            # Regra Tabela B CST / Guia Prático p. 82 e 107:
            # CST final 30, 40, 41, 50, 60 (e monofásicos 02, 15, 53, 61) exigem BC, ALIQ e ICMS = 0,00
            if cst_2 in CST_SEM_ICMS_PROPRIO:
                p_icms = ZERO
                v_bc = ZERO
                v_icms = ZERO
            elif cst_2 in ("00", "10", "20", "70") and p_icms == ZERO:
                erro_item = f"Item {idx_det} com CST {cst_3} mas alíquota de ICMS zerada no XML."
                break

            deduz_item = (ind_deduz == "1") or (ind_deduz == "" and deson_abatida_no_vnf)
            abat_item = v_icms_deson_item if deduz_item else ZERO

            # Seção 10 Guia Prático 2026: VL_OPR não inclui IBS, CBS ou IS
            vl_opr_item = v_prod - v_desc - abat_item + v_frete + v_seg + v_outro

            vl_red_bc_item = ZERO
            if cst_2 in ("20", "70"):
                diff_red = vl_opr_item - v_bc
                if diff_red > ZERO:
                    vl_red_bc_item = diff_red
                else:
                    p_red = to_dec(_find_text(icms_leaf, "pRedBC"))
                    if p_red > ZERO and v_bc > ZERO:
                        vl_red_bc_item = (v_bc * p_red / (Decimal("100.00") - p_red)).quantize(
                            TWOPLACES, rounding=ROUND_HALF_UP
                        )
                    if vl_red_bc_item <= ZERO:
                        erro_item = (
                            f"Item {idx_det} com CST {cst_3} (redução de BC) sem valor reduzido "
                            "(PVA exige VL_RED_BC > 0 para CST x20/x70)."
                        )
                        break

            chave_c190 = (cst_3, cfop, p_icms)
            grp = grupos_c190.get(chave_c190)
            if grp is None:
                grp = C190Group(cst_icms=cst_3, cfop=cfop, aliq_icms=p_icms)
                grupos_c190[chave_c190] = grp

            grp.vl_opr += vl_opr_item
            grp.vl_bc_icms += v_bc
            grp.vl_icms += v_icms
            grp.vl_red_bc += vl_red_bc_item

        if erro_item:
            rejeitadas.append(
                XmlRejeitado(origem, cat_erro_item, erro_item, chv_nfe, ser_fmt, num_fmt, dt_doc_br, mod)
            )
            continue

        c190_ordenados = sorted(
            grupos_c190.values(),
            key=lambda g: (g.cst_icms, g.cfop, g.aliq_icms),
        )

        soma_opr = sum((g.vl_opr for g in c190_ordenados), ZERO)
        soma_bc = sum((g.vl_bc_icms for g in c190_ordenados), ZERO)
        soma_icms = sum((g.vl_icms for g in c190_ordenados), ZERO)

        diff_doc = vl_nf_tot - soma_opr
        if abs(diff_doc) > Decimal("0.05"):
            rejeitadas.append(
                XmlRejeitado(
                    origem, "erro",
                    f"Divergência entre vNF ({fmt_sped(vl_nf_tot)}) e soma de VL_OPR dos itens ({fmt_sped(soma_opr)}).",
                    chv_nfe, ser_fmt, num_fmt, dt_doc_br, mod,
                )
            )
            continue
        elif diff_doc != ZERO:
            maior_grp = max(c190_ordenados, key=lambda g: g.vl_opr)
            maior_grp.vl_opr += diff_doc
            avisos_nota.append(f"Ajuste de rateio de {fmt_sped(diff_doc)} aplicado ao VL_OPR.")

        # 9. Resolução do Participante 0150 (somente após todas as validações da NF-e Modelo 55 passarem!)
        cod_part_val = ""
        dest_nome_ui = ""
        dest_doc_ui = ""
        eh_novo_0150 = False
        part_obj: Participante0150 | None = None

        if mod == "55":
            part_obj, eh_novo_0150, dest_nome_ui, dest_doc_ui, erro_part = _resolver_participante_mod55(
                dest_el=dest,
                emit_el=emit,
                sped_cnpj=sped.cnpj,
                catalogo_0150=catalogo_0150,
                cod_parts_usados=cod_parts_usados,
                prox_num_container=prox_cod_part_num,
            )
            if erro_part or part_obj is None:
                rejeitadas.append(
                    XmlRejeitado(
                        origem, "erro",
                        erro_part or "Falha ao identificar destinatário para o Registro 0150.",
                        chv_nfe, ser_fmt, num_fmt, dt_doc_br, mod,
                    )
                )
                continue
            cod_part_val = part_obj.cod_part
            if eh_novo_0150:
                novos_0150_por_cod[part_obj.cod_part] = part_obj
            elif part_obj.cod_part in novos_0150_por_cod:
                # Reutilizou um participante recém-criado por outra NF-e deste mesmo lote
                pass

        ind_pgto_val, ind_frt_val = _extrair_ind_pgto_e_frt(inf_nfe, mod)

        nota = NotaExtemporanea(
            arquivo_origem=origem,
            chv_nfe=chv_nfe,
            ser=ser_fmt,
            num_doc=num_fmt,
            dt_doc=dt_doc_sped,
            dt_doc_iso=dt_doc_iso,
            dt_doc_br=dt_doc_br,
            mes_ref=mes_ref,
            mes_ref_br=mes_ref_br,
            vl_doc=vl_nf_tot,
            vl_desc=vl_desc_tot,
            vl_abat_nt=vl_abat_nt_tot,
            vl_merc=vl_prod_tot,
            vl_frt=vl_frt_tot,
            vl_seg=vl_seg_tot,
            vl_out_da=vl_out_tot,
            vl_bc_icms=soma_bc,
            vl_icms=soma_icms,
            qtd_itens=len(dets),
            cod_mod=mod,
            cod_part=cod_part_val,
            dest_nome=dest_nome_ui,
            dest_doc_fmt=dest_doc_ui,
            novo_0150=eh_novo_0150,
            participante_0150=part_obj,
            dt_e_s=dt_es_sped,
            ind_pgto=ind_pgto_val,
            ind_frt=ind_frt_val,
            vl_pis=vl_pis_tot if mod == "55" else ZERO,
            vl_cofins=vl_cofins_tot if mod == "55" else ZERO,
            c190_list=c190_ordenados,
            avisos=avisos_nota,
        )

        aceitas.append(nota)
        chaves_vistas_lote.add(chv_nfe)
        docs_vistos_lote.add((mod, ser_int, num_int))

    # Ordena por Modelo (55 depois 65, padrão Superus), Data, Série e Número
    aceitas.sort(key=lambda n: (n.cod_mod, n.dt_doc_iso, int(n.ser), int(n.num_doc)))

    # Consolida resumos para a interface visual
    qtd_mod55 = sum(1 for n in aceitas if n.cod_mod == "55")
    qtd_mod65 = sum(1 for n in aceitas if n.cod_mod == "65")
    qtd_novos_0150 = len(novos_0150_por_cod)
    tot_vl_doc = sum((n.vl_doc for n in aceitas), ZERO)
    tot_vl_bc = sum((n.vl_bc_icms for n in aceitas), ZERO)
    tot_vl_icms = sum((n.vl_icms for n in aceitas), ZERO)
    tot_c190 = sum(len(n.c190_list) for n in aceitas)

    por_competencia: dict[str, dict[str, Any]] = {}
    for n in aceitas:
        comp = por_competencia.get(n.mes_ref)
        if comp is None:
            comp = {
                "mes_ref": n.mes_ref,
                "mes_ref_br": n.mes_ref_br,
                "qtd_notas": 0,
                "qtd_mod55": 0,
                "qtd_mod65": 0,
                "vl_doc": ZERO,
                "vl_bc_icms": ZERO,
                "vl_icms": ZERO,
                "dt_vcto_sugerida": sugerir_vencimento_ro(n.mes_ref),
            }
            por_competencia[n.mes_ref] = comp
        comp["qtd_notas"] += 1
        if n.cod_mod == "55":
            comp["qtd_mod55"] += 1
        else:
            comp["qtd_mod65"] += 1
        comp["vl_doc"] += n.vl_doc
        comp["vl_bc_icms"] += n.vl_bc_icms
        comp["vl_icms"] += n.vl_icms

    lista_competencias = []
    for k in sorted(por_competencia.keys(), key=lambda mr: (int(mr[2:]), int(mr[:2]))):
        c = por_competencia[k]
        if c["qtd_mod55"] > 0 and c["qtd_mod65"] > 0:
            rotulo_mod = "NF-E/NFC-E"
        elif c["qtd_mod55"] > 0:
            rotulo_mod = "NF-E"
        else:
            rotulo_mod = "NFC-E"
        lista_competencias.append({
            "mes_ref": c["mes_ref"],
            "mes_ref_br": c["mes_ref_br"],
            "qtd_notas": c["qtd_notas"],
            "qtd_mod55": c["qtd_mod55"],
            "qtd_mod65": c["qtd_mod65"],
            "txt_compl_sugerido": f"ICMS EXTEMPORANEO {rotulo_mod} REF {c['mes_ref_br']}",
            "vl_doc": str(c["vl_doc"]),
            "vl_doc_fmt": fmt_brl_ui(c["vl_doc"]),
            "vl_bc_icms": str(c["vl_bc_icms"]),
            "vl_bc_icms_fmt": fmt_brl_ui(c["vl_bc_icms"]),
            "vl_icms": str(c["vl_icms"]),
            "vl_icms_fmt": fmt_brl_ui(c["vl_icms"]),
            "tem_icms": c["vl_icms"] > ZERO,
            "dt_vcto_sugerida": c["dt_vcto_sugerida"],
        })

    por_cfop_cst: dict[tuple[str, str, Decimal], dict[str, Decimal]] = defaultdict(
        lambda: {"vl_opr": ZERO, "vl_bc_icms": ZERO, "vl_icms": ZERO}
    )
    for n in aceitas:
        for g in n.c190_list:
            agg = por_cfop_cst[(g.cst_icms, g.cfop, g.aliq_icms)]
            agg["vl_opr"] += g.vl_opr
            agg["vl_bc_icms"] += g.vl_bc_icms
            agg["vl_icms"] += g.vl_icms

    resumo_analitico = [
        {
            "cst_icms": k[0],
            "cfop": k[1],
            "aliq_icms": fmt_sped(k[2]) + "%",
            "vl_opr_fmt": fmt_brl_ui(v["vl_opr"]),
            "vl_bc_icms_fmt": fmt_brl_ui(v["vl_bc_icms"]),
            "vl_icms_fmt": fmt_brl_ui(v["vl_icms"]),
        }
        for k, v in sorted(por_cfop_cst.items())
    ]

    contagem_rej = Counter(r.categoria for r in rejeitadas)

    return {
        "aceitas_objs": aceitas,
        "rejeitadas_objs": rejeitadas,
        "resumo": {
            "total_arquivos_lidos": len(payloads),
            "qtd_aceitas": len(aceitas),
            "qtd_mod55": qtd_mod55,
            "qtd_mod65": qtd_mod65,
            "qtd_novos_0150": qtd_novos_0150,
            "qtd_c190_gerados": tot_c190,
            "qtd_rejeitadas": len(rejeitadas),
            "contagem_rejeitadas": dict(contagem_rej),
            "tot_vl_doc": str(tot_vl_doc),
            "tot_vl_doc_fmt": fmt_brl_ui(tot_vl_doc),
            "tot_vl_bc_fmt": fmt_brl_ui(tot_vl_bc),
            "tot_vl_icms": str(tot_vl_icms),
            "tot_vl_icms_fmt": fmt_brl_ui(tot_vl_icms),
            "novo_deb_esp_fmt": fmt_brl_ui(sped.deb_esp_atual + tot_vl_icms),
            "competencias": lista_competencias,
            "resumo_analitico": resumo_analitico,
            "notas_aceitas": [
                {
                    "arquivo_origem": n.arquivo_origem,
                    "cod_mod": n.cod_mod,
                    "cod_part": n.cod_part,
                    "dest_nome": n.dest_nome,
                    "dest_doc_fmt": n.dest_doc_fmt,
                    "novo_0150": n.novo_0150,
                    "ser": n.ser,
                    "num_doc": n.num_doc,
                    "chv_nfe": n.chv_nfe,
                    "dt_doc_br": n.dt_doc_br,
                    "mes_ref_br": n.mes_ref_br,
                    "qtd_itens": n.qtd_itens,
                    "qtd_c190": len(n.c190_list),
                    "vl_doc_fmt": fmt_brl_ui(n.vl_doc),
                    "vl_bc_icms_fmt": fmt_brl_ui(n.vl_bc_icms),
                    "vl_icms_fmt": fmt_brl_ui(n.vl_icms),
                    "preview_sped": n.to_preview_lines(),
                }
                for n in aceitas
            ],
            "notas_rejeitadas": [asdict(r) for r in rejeitadas],
        },
    }


@dataclass
class ConfigE116Competencia:
    mes_ref: str       # mmaaaa
    cod_or: str        # ex.: '090' ou '000'
    dt_vcto: str       # DD/MM/AAAA ou ddmmaaaa
    cod_rec: str       # ex.: '1662' (SEFIN-RO)
    txt_compl: str = ""


def _inserir_novos_0150_no_bloco_0(linhas: list[str], notas: list[NotaExtemporanea]) -> tuple[list[str], int]:
    """
    Insere no Bloco 0 todos os novos registros |0150| necessários para as NF-e Modelo 55,
    garantindo unicidade de COD_PART e posição hierárquica exata (após último 0150/0175 ou antes de 0190..0990).
    """
    cods_existentes: set[str] = set()
    idx_0001 = -1
    idx_0990 = -1
    ultimo_0150_ou_0175 = -1

    for i, ln in enumerate(linhas):
        sep2 = ln.find("|", 1)
        if sep2 == -1:
            continue
        reg = ln[1:sep2]
        if reg == "0001":
            idx_0001 = i
        elif reg == "0150":
            parts = ln.split("|")
            if len(parts) > 2:
                cods_existentes.add(parts[2].strip())
            ultimo_0150_ou_0175 = i
        elif reg == "0175":
            ultimo_0150_ou_0175 = i
        elif reg == "0990":
            idx_0990 = i
            break

    if idx_0990 == -1:
        raise ValueError("Bloco 0 (|0990|) não encontrado no arquivo SPED.")

    novos_0150_linhas: list[str] = []
    for n in notas:
        if n.cod_mod == "55" and n.participante_0150 is not None:
            cp = n.participante_0150.cod_part
            if cp not in cods_existentes:
                cods_existentes.add(cp)
                novos_0150_linhas.append(n.participante_0150.to_sped_line())

    if not novos_0150_linhas:
        return linhas, 0

    if idx_0001 != -1 and linhas[idx_0001] != "|0001|0|":
        linhas[idx_0001] = "|0001|0|"

    if ultimo_0150_ou_0175 != -1:
        pos_insert = ultimo_0150_ou_0175 + 1
    else:
        pos_insert = idx_0990
        for i in range(0, idx_0990 + 1):
            sep2 = linhas[i].find("|", 1)
            if sep2 != -1:
                reg = linhas[i][1:sep2]
                if reg.startswith("0") and reg > "0175":
                    pos_insert = i
                    break

    linhas[pos_insert:pos_insert] = novos_0150_linhas
    return linhas, len(novos_0150_linhas)


def injetar_extemporaneas_no_sped(
    sped: SpedContext,
    notas: list[NotaExtemporanea],
    modo_bloco_e: str = "e110_e116",  # 'e110_e116' | 'apenas_e110' | 'nao_alterar'
    configs_e116: dict[str, ConfigE116Competencia] | None = None,
    caminho_saida: str | None = None,
) -> dict[str, Any]:
    if not notas:
        raise ValueError("Nenhuma nota fiscal extemporânea válida para injetar no arquivo SPED.")

    if modo_bloco_e not in ("e110_e116", "apenas_e110", "nao_alterar"):
        raise ValueError(f"Modo do Bloco E inválido: {modo_bloco_e!r}")

    linhas = list(sped.linhas)

    # 1. Bloco 0: Insere novos participantes |0150| das NF-e Modelo 55 (se houver)
    linhas, qtd_0150_injetados = _inserir_novos_0150_no_bloco_0(linhas, notas)

    # 2. Bloco C: Garante |C001|0| e posiciona Modelo 55 e Modelo 65 preservando agrupamento Superus
    c001_idx = -1
    c990_idx = -1
    for i, ln in enumerate(linhas):
        if ln.startswith("|C001|"):
            c001_idx = i
        elif ln.startswith("|C990|"):
            c990_idx = i
            break

    if c001_idx == -1 or c990_idx == -1:
        raise ValueError("Bloco C (|C001| .. |C990|) não encontrado no arquivo SPED.")

    if linhas[c001_idx] != "|C001|0|":
        linhas[c001_idx] = "|C001|0|"

    # Fim da faixa C100..C199 (antes de C300..C897 ou C990)
    fim_secao_c100 = c990_idx
    primeiro_mod65_idx = -1
    for i in range(c001_idx + 1, c990_idx):
        ln = linhas[i]
        sep2 = ln.find("|", 1)
        if sep2 != -1:
            reg = ln[1:sep2]
            if reg == "C100" and primeiro_mod65_idx == -1:
                parts = ln.split("|")
                if len(parts) > 5 and parts[5] == "65":
                    primeiro_mod65_idx = i
            if reg.startswith("C") and reg > "C199" and reg != "C990":
                fim_secao_c100 = i
                break

    notas_mod55 = [n for n in notas if n.cod_mod == "55"]
    notas_mod65 = [n for n in notas if n.cod_mod == "65"]

    linhas_c_mod65: list[str] = []
    for n in notas_mod65:
        linhas_c_mod65.extend(n.to_sped_lines())

    linhas_c_mod55: list[str] = []
    for n in notas_mod55:
        linhas_c_mod55.extend(n.to_sped_lines())

    # Insere primeiro no índice maior (fim_secao_c100 para Mod 65) e depois no menor (antes das Mod 65 para Mod 55)
    if linhas_c_mod65:
        linhas[fim_secao_c100:fim_secao_c100] = linhas_c_mod65

    if linhas_c_mod55:
        pos_mod55 = primeiro_mod65_idx if primeiro_mod65_idx != -1 else fim_secao_c100
        linhas[pos_mod55:pos_mod55] = linhas_c_mod55

    # 3. Atualiza Bloco E (E110 campo 15 DEB_ESP e opcionalmente E116)
    tot_icms_extemp = sum((n.vl_icms for n in notas), ZERO)
    novas_linhas_e116: list[str] = []
    novo_deb_esp = sped.deb_esp_atual

    if modo_bloco_e in ("e110_e116", "apenas_e110"):
        novo_deb_esp = sped.deb_esp_atual + tot_icms_extemp
        e110_idx_atual = -1
        for i, ln in enumerate(linhas):
            if ln.startswith("|E110|"):
                e110_idx_atual = i
                break
        if e110_idx_atual == -1:
            raise ValueError("Registro |E110| não localizado durante a gravação.")

        partes_e110 = linhas[e110_idx_atual].split("|")
        partes_e110[15] = fmt_sped(novo_deb_esp)
        linhas[e110_idx_atual] = "|".join(partes_e110)

        if modo_bloco_e == "e110_e116" and tot_icms_extemp > ZERO:
            icms_por_mes: dict[str, Decimal] = defaultdict(lambda: ZERO)
            mods_por_mes: dict[str, set[str]] = defaultdict(set)
            for n in notas:
                if n.vl_icms > ZERO:
                    icms_por_mes[n.mes_ref] += n.vl_icms
                    mods_por_mes[n.mes_ref].add(n.cod_mod)

            for mes_ref in sorted(icms_por_mes.keys(), key=lambda mr: (int(mr[2:]), int(mr[:2]))):
                vl_or = icms_por_mes[mes_ref]
                if vl_or <= ZERO:
                    continue
                mods_mes = mods_por_mes[mes_ref]
                if "55" in mods_mes and "65" in mods_mes:
                    rotulo = "NF-E/NFC-E"
                elif "55" in mods_mes:
                    rotulo = "NF-E"
                else:
                    rotulo = "NFC-E"

                cfg = (configs_e116 or {}).get(mes_ref)
                if cfg is None:
                    cod_or = "090"
                    dt_vcto_fmt = normalizar_data_vcto(sugerir_vencimento_ro(mes_ref))
                    cod_rec = "1662"  # SEFIN-RO: 1662 = ICMS Denúncia Espontânea / Extemporâneo
                    txt_compl = f"ICMS EXTEMPORANEO {rotulo} REF {mes_ref[:2]}/{mes_ref[2:]}"
                else:
                    cod_or = cfg.cod_or.strip() or "090"
                    if cod_or not in ("000", "003", "004", "005", "006", "090"):
                        raise ValueError(f"COD_OR inválido para E116: {cod_or!r}")
                    dt_vcto_fmt = normalizar_data_vcto(cfg.dt_vcto)
                    cod_rec = cfg.cod_rec.strip()
                    if not cod_rec:
                        raise ValueError(
                            f"Informe o Código de Receita Estadual (COD_REC) para o registro E116 da competência {mes_ref[:2]}/{mes_ref[2:]}."
                        )
                    txt_compl = cfg.txt_compl.strip().replace("|", " ")

                campos_e116 = [
                    "E116",
                    cod_or,             # 02 COD_OR
                    fmt_sped(vl_or),    # 03 VL_OR
                    dt_vcto_fmt,        # 04 DT_VCTO (ddmmaaaa)
                    cod_rec,            # 05 COD_REC
                    "",                 # 06 NUM_PROC
                    "",                 # 07 IND_PROC
                    "",                 # 08 PROC
                    txt_compl,          # 09 TXT_COMPL
                    mes_ref,            # 10 MES_REF (mmaaaa)
                ]
                novas_linhas_e116.append("|" + "|".join(campos_e116) + "|")

            insert_e116_idx = e110_idx_atual + 1
            while insert_e116_idx < len(linhas):
                ln = linhas[insert_e116_idx]
                sep2 = ln.find("|", 1)
                reg = ln[1:sep2] if sep2 != -1 else ""
                if reg in ("E111", "E112", "E113", "E115", "E116"):
                    insert_e116_idx += 1
                else:
                    break
            linhas[insert_e116_idx:insert_e116_idx] = novas_linhas_e116

    # 4. Recalcula encerramentos de bloco (0990, C990 e E990) e reconstrói Bloco 9 (9001, 9900, 9990, 9999)
    linhas = _recalcular_totalizadores_sped(linhas)

    # 5. Auditoria estrutural e fiscal pós-geração
    auditoria = auditar_sped(linhas, modo_bloco_e=modo_bloco_e)
    if not auditoria["aprovado"]:
        raise RuntimeError(
            "Falha na auto-auditoria estrutural do SPED gerado: " + "; ".join(auditoria["erros"])
        )

    # 6. Gravação do novo arquivo preservando ISO-8859-1 (latin-1) e CRLF (\r\n)
    if not caminho_saida:
        p_orig = Path(sped.caminho)
        stem = p_orig.stem
        if stem.endswith("_Original"):
            novo_nome = stem[:-9] + "_ComExtemporaneas.txt"
        else:
            novo_nome = stem + "_ComExtemporaneas.txt"
        caminho_saida = str(p_orig.with_name(novo_nome))

    p_out = Path(caminho_saida)
    if p_out.resolve() == Path(sped.caminho).resolve():
        raise ValueError("Por segurança, o arquivo de saída não pode sobrescrever o SPED original.")

    nl_str = sped.newline_bytes.decode("latin-1")
    conteudo_final = nl_str.join(linhas) + nl_str
    raw_out = conteudo_final.encode("latin-1", errors="replace")
    p_out.parent.mkdir(parents=True, exist_ok=True)
    p_out.write_bytes(raw_out)

    return {
        "caminho_saida": str(p_out.resolve()),
        "nome_arquivo_saida": p_out.name,
        "tamanho_bytes": len(raw_out),
        "total_linhas_antes": sped.total_linhas,
        "total_linhas_depois": len(linhas),
        "qtd_0150_injetados": qtd_0150_injetados,
        "qtd_notas_injetadas": len(notas),
        "qtd_mod55_injetadas": len(notas_mod55),
        "qtd_mod65_injetadas": len(notas_mod65),
        "qtd_c190_injetados": sum(len(n.c190_list) for n in notas),
        "qtd_e116_injetados": len(novas_linhas_e116),
        "deb_esp_antes_fmt": fmt_brl_ui(sped.deb_esp_atual),
        "deb_esp_depois_fmt": fmt_brl_ui(novo_deb_esp),
        "icms_extemp_fmt": fmt_brl_ui(tot_icms_extemp),
        "auditoria": auditoria,
    }


def _ordem_bloco_registro(reg: str) -> tuple[int, str]:
    ordem_blocos = {"0": 0, "B": 1, "C": 2, "D": 3, "E": 4, "G": 5, "H": 6, "K": 7, "1": 8, "9": 9}
    return (ordem_blocos.get(reg[0], 99), reg)


def _recalcular_totalizadores_sped(linhas: list[str]) -> list[str]:
    idx_9001 = -1
    for i, ln in enumerate(linhas):
        if ln.startswith("|9001|"):
            idx_9001 = i
            break
    if idx_9001 == -1:
        raise ValueError("Bloco 9 (|9001|) não encontrado no arquivo SPED.")

    corpo = linhas[:idx_9001]

    # Recalcula QTD_LIN_0 em |0990|, QTD_LIN_C em |C990| e QTD_LIN_E em |E990|
    qtd_0 = 0
    qtd_c = 0
    qtd_e = 0
    pos_0990 = -1
    pos_c990 = -1
    pos_e990 = -1
    for i, ln in enumerate(corpo):
        sep2 = ln.find("|", 1)
        reg = ln[1:sep2]
        if reg.startswith("0"):
            qtd_0 += 1
            if reg == "0990":
                pos_0990 = i
        elif reg.startswith("C"):
            qtd_c += 1
            if reg == "C990":
                pos_c990 = i
        elif reg.startswith("E"):
            qtd_e += 1
            if reg == "E990":
                pos_e990 = i

    if pos_0990 != -1:
        corpo[pos_0990] = f"|0990|{qtd_0}|"
    if pos_c990 != -1:
        corpo[pos_c990] = f"|C990|{qtd_c}|"
    if pos_e990 != -1:
        corpo[pos_e990] = f"|E990|{qtd_e}|"

    # Conta ocorrências de cada registro no corpo (0000 .. 1990)
    contagens: Counter[str] = Counter()
    ordem_original_9900: list[str] = []
    for ln in linhas[idx_9001:]:
        if ln.startswith("|9900|"):
            p = ln.split("|")
            if len(p) > 2:
                ordem_original_9900.append(p[2])

    for ln in corpo:
        sep2 = ln.find("|", 1)
        reg = ln[1:sep2]
        contagens[reg] += 1

    contagens["9001"] = 1
    contagens["9990"] = 1
    contagens["9999"] = 1

    todos_regs = set(contagens.keys()) | {"9900"}
    qtd_linhas_9900 = len(todos_regs)
    contagens["9900"] = qtd_linhas_9900

    # Preserva a ordem de 9900 do ERP e insere eventuais novos registros (como 0150 ou E116) na posição canônica do bloco
    regs_ordenados = sorted(todos_regs, key=_ordem_bloco_registro)
    if ordem_original_9900:
        novos = [r for r in regs_ordenados if r not in ordem_original_9900]
        lista_final_regs = [r for r in ordem_original_9900 if r in todos_regs]
        for nr in novos:
            pos_canon = regs_ordenados.index(nr)
            inserido = False
            for ant in reversed(regs_ordenados[:pos_canon]):
                if ant in lista_final_regs:
                    idx_ant = lista_final_regs.index(ant)
                    lista_final_regs.insert(idx_ant + 1, nr)
                    inserido = True
                    break
            if not inserido:
                lista_final_regs.insert(0, nr)
    else:
        lista_final_regs = regs_ordenados

    bloco9: list[str] = ["|9001|0|"]
    for r in lista_final_regs:
        bloco9.append(f"|9900|{r}|{contagens[r]}|")

    # Guia Prático p. 326: QTD_LIN_9 soma 9001 + todos 9900 + 9990 + 9999
    qtd_lin_9 = 1 + len(lista_final_regs) + 1 + 1
    bloco9.append(f"|9990|{qtd_lin_9}|")

    total_arquivo = len(corpo) + len(bloco9) + 1
    bloco9.append(f"|9999|{total_arquivo}|")

    return corpo + bloco9


def auditar_sped(linhas: list[str], modo_bloco_e: str = "e110_e116") -> dict[str, Any]:
    """
    Executa verificações estruturais e aritméticas equivalentes ao pré-validador do PVA:
    - Quantidade exata de campos/pipes nos registros 0150, C100, C190, E110, E116, 9900, 9990, 9999
    - Existência e unicidade de todo COD_PART no 0150 referenciado por C100 (Modelo 55)
    - Batimento de soma VL_OPR, VL_BC_ICMS, VL_ICMS, VL_BC_ICMS_ST, VL_ICMS_ST e VL_IPI entre C100 (COD_SIT=01) e C190
    - Batimento de todos os encerramentos de bloco (0990, B990, C990, D990, E990, G990, H990, K990, 1990, 9990)
    - Batimento de todos os registros 9900 e do encerramento 9999
    - Batimento E110 (VL_ICMS_RECOLHER + DEB_ESP == soma E116.VL_OR) quando modo_bloco_e == 'e110_e116'
    """
    erros: list[str] = []
    avisos: list[str] = []

    contagem_real: Counter[str] = Counter()
    contagem_blocos: Counter[str] = Counter()
    declarado_9900: dict[str, int] = {}
    declarado_fechamento: dict[str, int] = {}
    cod_parts_0150: set[str] = set()

    c100_extemp_atual: tuple[int, list[str]] | None = None
    c190_filhos_atuais: list[list[str]] = []

    vl_icms_recolher_e110 = ZERO
    deb_esp_e110 = ZERO
    soma_vl_or_e116 = ZERO
    qtd_e116 = 0
    soma_icms_sit01_saida = ZERO

    def _fechar_conferencia_c100() -> None:
        nonlocal c100_extemp_atual, c190_filhos_atuais
        if c100_extemp_atual is None:
            return
        num_linha, p = c100_extemp_atual
        if not c190_filhos_atuais:
            erros.append(f"Linha {num_linha}: C100 extemporâneo sem registros filhos C190.")
        else:
            vl_doc_c100 = to_dec(p[12])
            vl_bc_c100 = to_dec(p[21])
            vl_icms_c100 = to_dec(p[22])
            s_opr = sum((to_dec(f[5]) for f in c190_filhos_atuais), ZERO)
            s_bc = sum((to_dec(f[6]) for f in c190_filhos_atuais), ZERO)
            s_icms = sum((to_dec(f[7]) for f in c190_filhos_atuais), ZERO)
            if vl_doc_c100 != s_opr:
                erros.append(
                    f"Linha {num_linha}: C100.VL_DOC ({fmt_sped(vl_doc_c100)}) != soma C190.VL_OPR ({fmt_sped(s_opr)})."
                )
            if vl_bc_c100 != s_bc:
                erros.append(
                    f"Linha {num_linha}: C100.VL_BC_ICMS ({fmt_sped(vl_bc_c100)}) != soma C190.VL_BC_ICMS ({fmt_sped(s_bc)})."
                )
            if vl_icms_c100 != s_icms:
                erros.append(
                    f"Linha {num_linha}: C100.VL_ICMS ({fmt_sped(vl_icms_c100)}) != soma C190.VL_ICMS ({fmt_sped(s_icms)})."
                )
            if p[5] == "55":
                s_bc_st = sum((to_dec(f[8]) for f in c190_filhos_atuais), ZERO)
                s_icms_st = sum((to_dec(f[9]) for f in c190_filhos_atuais), ZERO)
                s_ipi = sum((to_dec(f[11]) for f in c190_filhos_atuais), ZERO)
                if to_dec(p[23]) != s_bc_st or to_dec(p[24]) != s_icms_st or to_dec(p[25]) != s_ipi:
                    erros.append(
                        f"Linha {num_linha}: C100 Modelo 55 com divergência de ST/IPI contra filhos C190."
                    )
        c100_extemp_atual = None
        c190_filhos_atuais = []

    for idx, ln in enumerate(linhas, start=1):
        if not (ln.startswith("|") and ln.endswith("|")):
            erros.append(f"Linha {idx} não inicia/termina com pipe '|'.")
            continue
        parts = ln.split("|")
        reg = parts[1]
        contagem_real[reg] += 1

        if reg == "0000" or reg.startswith("0"):
            contagem_blocos["0990"] += 1
        elif reg == "9999" or reg.startswith("9"):
            contagem_blocos["9990"] += 1
        else:
            contagem_blocos[f"{reg[0]}990"] += 1

        if reg == "C100" or not reg.startswith("C1"):
            _fechar_conferencia_c100()

        if reg == "0150":
            if len(parts) != 15:  # '' + 13 campos + '' = 15 elementos -> 14 pipes
                erros.append(f"Linha {idx}: 0150 com {len(parts) - 2} campos (esperado 13).")
            else:
                cp = parts[2].strip()
                if not cp:
                    erros.append(f"Linha {idx}: 0150 com COD_PART vazio.")
                elif cp in cod_parts_0150:
                    erros.append(f"Linha {idx}: 0150 com COD_PART duplicado ({cp!r}).")
                else:
                    cod_parts_0150.add(cp)

        elif reg == "C100":
            if len(parts) != 31:  # '' + 29 campos + '' = 31 elementos -> 30 pipes
                erros.append(f"Linha {idx}: C100 com {len(parts) - 2} campos (esperado 29).")
            elif parts[5] == "65" and parts[6] == "01":
                c100_extemp_atual = (idx, parts)
                c190_filhos_atuais = []
                if parts[4] != "":
                    erros.append(f"Linha {idx}: C100 modelo 65 não deve preencher COD_PART.")
                if len(parts[7]) != 3:
                    erros.append(f"Linha {idx}: C100 modelo 65 exige SER com 3 posições (encontrado {parts[7]!r}).")
                if any(parts[k] != "" for k in range(23, 30)):
                    erros.append(f"Linha {idx}: C100 modelo 65 exige campos 23..29 vazios (Exceção 9).")
                if parts[2] == "1":
                    soma_icms_sit01_saida += to_dec(parts[22])
            elif parts[5] == "55" and parts[6] == "01" and parts[3] == "0":
                c100_extemp_atual = (idx, parts)
                c190_filhos_atuais = []
                cp_ref = parts[4].strip()
                if not cp_ref:
                    erros.append(f"Linha {idx}: C100 modelo 55 exige COD_PART preenchido.")
                elif cp_ref not in cod_parts_0150:
                    erros.append(f"Linha {idx}: C100 modelo 55 referencia COD_PART {cp_ref!r} inexistente no 0150.")
                if len(parts[7]) != 3:
                    erros.append(f"Linha {idx}: C100 modelo 55 exige SER com 3 posições (encontrado {parts[7]!r}).")
                if parts[2] == "1":
                    soma_icms_sit01_saida += to_dec(parts[22])
            elif parts[2] == "1" and parts[6] in ("01", "07", "10"):
                soma_icms_sit01_saida += to_dec(parts[22])

        elif reg == "C190":
            if len(parts) != 14:  # '' + 12 campos + '' = 14 elementos -> 13 pipes
                erros.append(f"Linha {idx}: C190 com {len(parts) - 2} campos (esperado 12).")
            elif c100_extemp_atual is not None:
                c190_filhos_atuais.append(parts)

        elif reg == "E110":
            if len(parts) != 17:  # '' + 15 campos + '' = 17 elementos -> 16 pipes
                erros.append(f"Linha {idx}: E110 com {len(parts) - 2} campos (esperado 15).")
            else:
                vl_icms_recolher_e110 = to_dec(parts[13])
                deb_esp_e110 = to_dec(parts[15])

        elif reg == "E116":
            if len(parts) != 12:  # '' + 10 campos + '' = 12 elementos -> 11 pipes
                erros.append(f"Linha {idx}: E116 com {len(parts) - 2} campos (esperado 10).")
            else:
                qtd_e116 += 1
                soma_vl_or_e116 += to_dec(parts[3])

        elif reg == "9900":
            if len(parts) != 5:
                erros.append(f"Linha {idx}: 9900 malformado.")
            else:
                declarado_9900[parts[2]] = int(parts[3])

        elif reg in ("0990", "B990", "C990", "D990", "E990", "G990", "H990", "K990", "1990", "9990", "9999"):
            declarado_fechamento[reg] = int(parts[2])

    _fechar_conferencia_c100()

    # Confere encerramentos de bloco
    for reg_fech, qtd_real in contagem_blocos.items():
        if reg_fech in declarado_fechamento and declarado_fechamento[reg_fech] != qtd_real:
            erros.append(
                f"Totalizador |{reg_fech}| declarou {declarado_fechamento[reg_fech]}, mas há {qtd_real} linhas no bloco."
            )

    if declarado_fechamento.get("9999") != len(linhas):
        erros.append(
            f"Totalizador |9999| declarou {declarado_fechamento.get('9999')}, mas o arquivo possui {len(linhas)} linhas."
        )

    # Confere 9900
    for r, q_real in contagem_real.items():
        q_decl = declarado_9900.get(r)
        if q_decl != q_real:
            erros.append(f"Registro |9900|{r}| declarou {q_decl}, mas existem {q_real} ocorrências no arquivo.")
    for r in declarado_9900:
        if r not in contagem_real:
            erros.append(f"Registro |9900|{r}| listado sem existir nenhuma linha |{r}| no arquivo.")

    # Confere E110 vs E116
    obrigacao_esperada = vl_icms_recolher_e110 + deb_esp_e110
    if modo_bloco_e == "e110_e116":
        if obrigacao_esperada > ZERO and soma_vl_or_e116 != obrigacao_esperada:
            avisos.append(
                f"Atenção no Bloco E: VL_ICMS_RECOLHER + DEB_ESP = {fmt_sped(obrigacao_esperada)}, "
                f"e a soma de E116.VL_OR está em {fmt_sped(soma_vl_or_e116)}."
            )
    elif modo_bloco_e == "apenas_e110" and obrigacao_esperada > ZERO and qtd_e116 == 0:
        avisos.append(
            f"DEB_ESP atualizado para {fmt_sped(deb_esp_e110)}. Lembre-se de preencher o registro E116 manualmente no PVA."
        )
    elif modo_bloco_e == "nao_alterar" and soma_icms_sit01_saida > ZERO:
        avisos.append(
            f"Há {fmt_sped(soma_icms_sit01_saida)} de ICMS em notas extemporâneas (COD_SIT=01). "
            "Como o Bloco E não foi alterado, atualize DEB_ESP e E116 dentro do PVA."
        )

    return {
        "aprovado": len(erros) == 0,
        "erros": erros,
        "avisos": avisos,
        "total_linhas": len(linhas),
        "qtd_tipos_registro": len(contagem_real),
    }
