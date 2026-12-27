"""Read the CNE price table and prepare the Gas LP distribution worksheet."""
import re
import unicodedata
from datetime import date
from urllib.parse import urljoin, urlsplit, unquote

import httpx
from decimal import Decimal
from io import BytesIO

from pypdf import PdfReader


MUNICIPIOS = (
    ("Jalpa", "Zacatecas", "Jalpa"),
    ("Tlaltenango", "Zacatecas", "Tlaltenango de Sánchez Román"),
    ("Colotlán", "Jalisco", "Colotlán"),
    ("Villa Guerrero", "Jalisco", "Villa Guerrero"),
    ("Monte Escobedo", "Zacatecas", "Monte Escobedo"),
    ("Huejúcar", "Jalisco", "Huejúcar"),
    ("Fresnillo", "Zacatecas", "Fresnillo"),
    ("Jerez", "Zacatecas", "Jerez"),
    ("Villanueva", "Zacatecas", "Villanueva"),
    ("Zacatecas", "Zacatecas", "Zacatecas"),
    ("Guadalupe", "Zacatecas", "Guadalupe"),
    ("Villa de Cos", "Zacatecas", "Villa de Cos"),
    ("Aguascalientes", "Aguascalientes", "Aguascalientes"),
    ("Villa Hidalgo", "Jalisco", "Villa Hidalgo"),
    ("San Juan", "Jalisco", "San Juan de los Lagos"),
    ("Encarnación", "Jalisco", "Encarnación de Díaz"),
    ("Teocaltiche", "Jalisco", "Teocaltiche"),
    ("Nochistlán", "Zacatecas", "Nochistlán de Mejía"),
)
REGLAS_CONFIRMADAS = {"Colotlán": "Tlaltenango", "Huejúcar": "Monte Escobedo"}
REGLAS_DE_LA_FOTO = {"Villanueva": "Jerez", "Zacatecas": "Guadalupe", "Villa de Cos": "Guadalupe"}
SIN_CILINDRO = {"Jalpa", "Aguascalientes"}


def _key(text: str) -> str:
    clean = unicodedata.normalize("NFKD", text)
    return " ".join("".join(c for c in clean if not unicodedata.combining(c)).casefold().split())


def calculate_weekly_prices(content: bytes, *, apply_photo_rules: bool = True) -> dict:
    reader = PdfReader(BytesIO(content))
    if not 1 <= len(reader.pages) <= 150:
        raise ValueError("El PDF debe tener entre 1 y 150 páginas.")
    municipality_by_key = {_key(f"{state} {name}"): label for label, state, name in MUNICIPIOS}
    official = {}
    validity = ""
    for page in reader.pages:
        page_text = page.extract_text() or ""
        for line in page_text.splitlines():
            heading = re.match(r"precios maximos vigentes (.+)", _key(line))
            if heading and not validity:
                validity = heading[1]
            match = re.fullmatch(r"\s*\d+\s+(.+?)\s+\$\s*([0-9]+\.[0-9]{2})\s+\$\s*([0-9]+\.[0-9]{2})\s*", line)
            if not match:
                continue
            label = municipality_by_key.get(_key(match[1]))
            if not label:
                continue
            prices = Decimal(match[2]), Decimal(match[3])
            if min(prices) <= 0 or (label in official and official[label] != prices):
                raise ValueError(f"El PDF contiene precios inválidos o distintos para {label}.")
            official[label] = prices
    if not validity:
        raise ValueError("No se encontró la vigencia. Sube el PDF de precios máximos de la CNE con texto seleccionable.")
    missing = [label for label, _, _ in MUNICIPIOS if label not in official]
    if missing:
        raise ValueError("Faltan precios en el PDF para " + ", ".join(missing) + ".")
    references = {**REGLAS_CONFIRMADAS, **(REGLAS_DE_LA_FOTO if apply_photo_rules else {})}
    rows = []
    for label, state, _ in MUNICIPIOS:
        reference = references.get(label)
        max_kg, max_liter = official[label]
        ref_kg, ref_liter = official[reference] if reference else (max_kg, max_liter)
        kg, liter = min(max_kg, ref_kg), min(max_liter, ref_liter)
        rows.append({
            "municipio": label, "estado": state, "kilo": f"{kg:.2f}", "litro": f"{liter:.2f}",
            "cilindro_30": None if label in SIN_CILINDRO else f"{kg * 30:.2f}",
            "tope_kilo": f"{max_kg:.2f}", "tope_litro": f"{max_liter:.2f}",
            "referencia": reference,
        })
    return {"vigencia": validity, "filas": rows}


CNE_PAGES = (
    "https://www.gob.mx/cne/articulos/precios-maximos-de-gas-lp-399035",
    "https://www.gob.mx/cne/documentos/precios-maximos-aplicables-de-gas-lp-399897",
)
MONTHS = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
    "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)
PERIOD = re.compile(
    r"\b(\d{1,2})(?: de ([a-z]+)(?: de (\d{4}))?)? al "
    r"(\d{1,2}) de ([a-z]+) de (\d{4})\b"
)


def _price_period(text: str):
    match = PERIOD.search(_key(re.sub(r"[_–—-]+", " ", text)))
    if not match:
        return None
    day, month, year, end_day, end_month, end_year = match.groups()
    try:
        last_month = MONTHS.index(end_month) + 1
        first_month = MONTHS.index(month) + 1 if month else last_month
        first_year = int(year) if year else int(end_year) - int(first_month > last_month)
        return date(first_year, first_month, int(day)), date(int(end_year), last_month, int(end_day))
    except ValueError:
        return None


def _read_cne(client: httpx.Client, url: str, limit: int) -> bytes:
    with client.stream("GET", url) as response:
        response.raise_for_status()
        result = bytearray()
        for chunk in response.iter_bytes():
            if len(result) + len(chunk) > limit:
                raise ValueError("El archivo publicado por la CNE supera el límite de lectura.")
            result.extend(chunk)
        return bytes(result)


def fetch_weekly_prices(day: date, *, apply_photo_rules: bool = True) -> dict:
    from html.parser import HTMLParser

    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.hrefs = []

        def handle_starttag(self, tag, attrs):
            href = dict(attrs).get("href")
            if tag == "a" and href:
                self.hrefs.append(href)

    available = False
    with httpx.Client(timeout=8, follow_redirects=False) as client:
        for page in CNE_PAGES:
            try:
                html = _read_cne(client, page, 8 * 1024 * 1024)
            except httpx.HTTPError:
                continue
            available = True
            links = Links()
            links.feed(html.decode("utf-8", errors="replace"))
            for href in links.hrefs:
                target = urlsplit(urljoin(page, href))
                if (target.scheme, target.netloc) != ("https", "www.gob.mx"):
                    continue
                if not re.fullmatch(r"/cms/uploads/attachment/file/\d+/[^/]+\.pdf", target.path, re.I):
                    continue
                filename = unquote(target.path.rsplit("/", 1)[-1])
                if not _key(filename.replace("_", " ")).startswith("precios maximos vigentes"):
                    continue
                period = _price_period(filename)
                if not period or not period[0] <= day <= period[1]:
                    continue
                url = f"https://www.gob.mx{target.path}"
                content = _read_cne(client, url, 8 * 1024 * 1024)
                if not content.startswith(b"%PDF-"):
                    raise ValueError("La CNE no devolvió un PDF válido.")
                result = calculate_weekly_prices(content, apply_photo_rules=apply_photo_rules)
                if _price_period(result["vigencia"]) != period:
                    raise ValueError("La vigencia escrita en el PDF no coincide con el enlace de la CNE.")
                return {**result, "fuente_url": url}
    if not available:
        raise httpx.RequestError("No se pudo consultar gob.mx.")
    raise LookupError("No encontramos un PDF de la CNE para esa fecha. Verifica la fecha o carga el PDF si ya lo tienes.")
