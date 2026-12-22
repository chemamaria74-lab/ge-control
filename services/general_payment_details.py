"""Payment instructions captured when a general invoice is issued."""


def invoice_pdf_notes(config: dict, notes: str | None = None) -> str:
    observations = str(notes or "").strip()
    clabe = str(config.get("clabe") or "").strip()
    if not clabe:
        return observations
    instructions = ["Datos para transferencia"]
    for key, label in (("titular_cuenta", "Beneficiario"), ("banco", "Banco")):
        value = str(config.get(key) or "").strip()
        if value:
            instructions.append(f"{label}: {value}")
    instructions.append(f"CLABE: {clabe}")
    return "\n\n".join(filter(None, (observations, "\n".join(instructions))))
