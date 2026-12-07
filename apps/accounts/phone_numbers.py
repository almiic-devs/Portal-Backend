import re


class PhoneNumberFormatError(ValueError):
    """Raised when a phone number cannot be normalized to E.164."""


def normalize_phone_number(value):
    """Normalize Nigerian local numbers and explicit international numbers to E.164."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if not re.fullmatch(r"[+0-9\s().-]+", raw) or raw.count("+") > 1 or ("+" in raw and not raw.startswith("+")):
        raise PhoneNumberFormatError(
            "Enter a valid phone number using digits, spaces, +, brackets or hyphens."
        )

    digits = re.sub(r"\D", "", raw)
    if raw.startswith("00"):
        normalized = f"+{digits[2:]}"
    elif raw.startswith("+"):
        normalized = f"+{digits}"
    elif len(digits) == 11 and digits.startswith("0"):
        normalized = f"+234{digits[1:]}"
    elif len(digits) == 10:
        normalized = f"+234{digits}"
    elif digits.startswith("234") and len(digits) == 13:
        normalized = f"+{digits}"
    else:
        raise PhoneNumberFormatError(
            "Use an 11-digit Nigerian number (for example 08012345678) or an international number with its country code."
        )

    # Some users type the domestic trunk zero after +234; remove it.
    if normalized.startswith("+2340") and len(normalized) == 15:
        normalized = "+234" + normalized[5:]

    count = len(normalized) - 1
    if not (8 <= count <= 15):
        raise PhoneNumberFormatError("Phone number must contain between 8 and 15 digits, including the country code.")
    return normalized
