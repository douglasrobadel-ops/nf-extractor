import io, os, re, tempfile, concurrent.futures, requests
from typing import List, Dict, Any
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from PIL import Image
import pdfplumber, pytesseract
from pdf2image import convert_from_path
from unidecode import unidecode

# ========= Configurações =========
API_KEY = os.getenv("OCR_API_KEY", "changeme")  # defina nas variáveis de ambiente (Render/Railway)
LANG = "por+eng"                                # OCR em Português + Inglês
MAX_WORKERS = int(os.getenv("WORKERS", "8"))    # paralelismo para velocidade
TIMEOUT = int(os.getenv("TIMEOUT", "25"))       # timeout por link (segundos)
TOL = 0.10                                      # tolerância numérica (~10%)

# Regex de números BR
money_re = re.compile(r"\b(?:\d{1,3}(?:\.\d{3})*|\d+)[.,]\d{2,4}\b")
qty_re   = re.compile(r"\b\d+(?:[.,]\d+)?\b")

# Dicionários de palavras-chave
BOLETO = {"boleto","ficha de compensacao","ficha de compensação","linha digitavel","linha digitável","recibo do pagador"}
SERVICO= {"nfs-e","nota fiscal de servico","nota fiscal de serviço","issqn","rps","prestador de servico","prestador de serviço","tomador de servico","tomador de serviço","código de serviço","cod. servico"}
NOTA   = {"danfe","nf-e","nfe","nfce","nfc-e","cf-e","sat","cupom fiscal","cupom","nota fiscal","chave de acesso","documento auxiliar"}
PAGTO  = {"forma de pagamento","pagamento","cartao","cartão","credito","crédito","debito","débito","parcelas","parcela","nsu",
          "autorizacao","autorização","bandeira","visa","master","mastercard","elo","hipercard","amex","pix","dinheiro",
          "troco","total a pagar","valor pago","valor a pagar","cielo","rede","getnet","stone","tef"}

# ========= Helpers básicos =========
def ntext(s): return unidecode(str(s or "")).lower().strip()

def parse_br(x):
    if x is None: return None
    s = re.sub(r"[^0-9,.-]", "", str(x).strip())
    if not s: return None
    if "," in s: s = s.replace(".", "").replace(",", ".")
    try: return float(s)
    except: return None

def q_ok(q):
    try:
        v = float(q)
        return v if 0 < v <= 1e6 else None
    except: return None

def ok(q, vu, vt):
    try:
        if None in (q,vu,vt): return False
        if q<=0 or vu<=0 or vt<=0: return False
        return abs(q*vu - vt)/max(vt,1e-9) <= TOL
    except: return False

def money_tokens(s): return money_re.findall(s or "")
def first_money_idx(s):
    m = money_re.search(s or "")
    return m.start() if m else -1

def is_payment_line(s): 
    t = ntext(s)
    return any(p in t for p in PAGTO) and len(money_tokens(s)) < 2

# ========= Classificação rápida =========
def classify_quick_text(text):
    t = ntext(text)
    if any(x in t for x in BOLETO): return "boleto"
    if any(x in t for x in SERVICO): return "servico"
    if any(x in t for x in NOTA):   return "nota_cupom"
    return "desconhecido"

# ========= Captura de texto rápida =========
def quick_text_pdf(path, max_pages=1):
    try:
        with pdfplumber.open(path) as pdf:
            pages = pdf.pages[:max_pages]
            txt = "\n".join([p.extract_text() or "" for p in pages])
            if txt.strip(): return txt
    except: pass
    try:
        imgs = convert_from_path(path, dpi=220, first_page=1, last_page=max_pages)
        return "\n".join([pytesseract.image_to_string(img, lang=LANG) or "" for img in imgs])
    except: return ""

def quick_text_img(path):
    try:
        img = Image.open(path)
        return pytesseract.image_to_string(img, lang=LANG) or ""
    except: return ""

# ========= Parsing linha a linha =========
def pick_from_text(raw):
    if not raw: return None, None, None
    mvals = [parse_br(x) for x in money_tokens(str(raw))]
    mvals = [p for p in mvals if p and p>0]
    if len(mvals) < 2: return None, None, None
    mvals.sort()
    vt = mvals[-1]                # maior = total
    vu = mvals[-2]                # penúltimo = unitário (regra prática)
    qts=[]
    for tok in qty_re.findall(str(raw)):
        if re.fullmatch(r"(?:\d{1,3}(?:\.\d{3})*|\d+)[.,]\d{2,4}", tok): continue
        q = q_ok(parse_br(tok))
        if q is not None: qts.append(q)
    qts = sorted(qts, key=lambda x: abs((vt/(vu or 1))-x))
    for q in qts:
        if ok(q,vu,vt): return q,vu,vt
    q = vt/(vu or 1)
    return (q,vu,vt) if ok(q,vu,vt) else (None,None,None)

def desc_from_line(raw, prev=None):
    raw = raw or ""
    idx = first_money_idx(raw)
    desc = raw[:idx] if idx>=0 else raw
    desc = re.sub(r"\s{2,}", " ", desc).strip()
    if (not desc or is_payment_line(desc)) and prev: desc = prev
    return desc

def items_from_lines(text):
    items=[]; prev=None
    for line in text.splitlines():
        if not line.strip(): continue
        if is_payment_line(line): break
        if not money_tokens(line):
            prev = line; continue
        q,vu,vt = pick_from_text(line)
        if not ok(q,vu,vt): 
            prev=None; continue
        desc = desc_from_line(line, prev); prev=None
        if desc and not is_payment_line(desc):
            items.append({
                "produto": desc, 
                "quantidade": round(float(q),3),
                "valor_unitario": round(float(vu),4),
                "valor_total": round(float(vt),2)
            })
    return items

# ========= Extrações rápidas =========
def extract_pdf_fast(path):
    # 1) Tabelas e texto do PDF (sem OCR) – rápido
    try:
        with pdfplumber.open(path) as pdf:
            # tentar tabelas das 3 primeiras páginas
            for pg in pdf.pages[:3]:
                tbls = pg.extract_tables() or []
                if tbls:
                    lines=[]
                    for tb in tbls:
                        for row in tb:
                            line = " ".join([str(c or "") for c in row])
                            if line.strip():
                                lines.append(line)
                    if lines:
                        its = items_from_lines("\n".join(lines))
                        if its: return its, "pdf-table"
            # tentar texto direto (3 primeiras páginas)
            text = "\n".join([(p.extract_text() or "") for p in pdf.pages[:3]])
            if text.strip():
                its = items_from_lines(text)
                if its: return its, "pdf-text"
    except: 
        pass
    # 2) OCR curto (1–2 páginas) – só se necessário
    try:
        imgs = convert_from_path(path, dpi=300, first_page=1, last_page=2)
        ocr = "\n".join([pytesseract.image_to_string(im, lang=LANG) or "" for im in imgs])
        its = items_from_lines(ocr)
        if its: return its, "pdf-ocr"
    except:
        pass
    return [], "falha"

def extract_image_fast(path):
    txt = quick_text_img(path)
    its = items_from_lines(txt)
    if its: return its, "img-ocr"
    return [], "falha"

# ========= Download =========
def download(url: str):
    s = requests.Session(); s.headers.update({"User-Agent":"Mozilla/5.0"})
    r = s.get(url, stream=True, timeout=TIMEOUT, allow_redirects=True)
    if r.status_code!=200:
        raise RuntimeError(f"HTTP {r.status_code}")
    mime = r.headers.get("Content-Type","").split(";")[0].lower()
    fd = tempfile.NamedTemporaryFile(delete=False)
    for ch in r.iter_content(65536):
        if ch: fd.write(ch)
    fd.close()
    return fd.name, mime

# ========= Pipeline por link =========
def process_one(url: str) -> Dict[str, Any]:
    try:
        path, mime = download(url)
        # Classificação rápida (sem gastar muito)
        if mime=="application/pdf" or path.lower().endswith(".pdf"):
            quick = quick_text_pdf(path, 1)
        else:
            quick = quick_text_img(path)
        cls = classify_quick_text(quick)
        if cls=="boleto":  return {"url":url,"status":"ignorado_boleto","detalhe":"boleto detectado","items":[]}
        if cls=="servico": return {"url":url,"status":"ignorado_servico","detalhe":"NFS-e detectada","items":[]}
        # Extração principal
        if mime=="application/pdf" or path.lower().endswith(".pdf"):
            items, how = extract_pdf_fast(path)
        else:
            items, how = extract_image_fast(path)
        return {"url":url,"status":"ok" if items else "sem_itens","detalhe":how, "items":items}
    except Exception as e:
        return {"url":url,"status":"erro","detalhe":str(e),"items":[]}

# ========= API =========
class BatchIn(BaseModel):
    urls: List[str]

class BatchOutItem(BaseModel):
    url: str
    status: str
    detalhe: str | None = None
    items: List[Dict[str, Any]]

class BatchOut(BaseModel):
    results: List[BatchOutItem]

app = FastAPI(title="NF Extractor API", version="1.0.0")

@app.get("/")
def health():
    return {"status":"ok","message":"NF Extractor API up"}

@app.post("/extract_batch", response_model=BatchOut)
def extract_batch(data: BatchIn, authorization: str = Header(default="")):
    # Bearer token simples
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = authorization.split(" ",1)[1]
    if token != API_KEY:
        raise HTTPException(status_code=403, detail="Invalid token")

    # Paralelismo para velocidade
    results=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = [ex.submit(process_one, u) for u in data.urls]
        for f in concurrent.futures.as_completed(futs):
            results.append(f.result())
    return {"results": results}
