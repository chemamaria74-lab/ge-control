"""Read the CNE price table and prepare the Gas LP distribution worksheet."""
import re
import unicodedata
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
