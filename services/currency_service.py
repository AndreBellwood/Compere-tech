import urllib.request
import json
import time

# Cache exchange rates for 12 hours
_RATES_CACHE = {
    "timestamp": 0,
    "rates": {
        "USD": 1.0,
        "ZAR": 18.25,
        "EUR": 0.92,
        "GBP": 0.79,
        "AED": 3.67,
        "AUD": 1.52,
        "CAD": 1.38,
        "CNY": 7.24,
        "JPY": 154.50
    }
}

CURRENCY_SYMBOLS = {
    "Document Default": "",
    "ZAR": "R",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "AED": "AED ",
    "AUD": "A$",
    "CAD": "C$",
    "CNY": "¥",
    "JPY": "¥"
}


def _fmt_price_number(amount: float) -> str:
    """Format a price amount: drop decimal zeros for values > 100k,
    otherwise keep 2 decimals for smaller amounts."""
    if amount is None:
        return "0"
    if abs(amount) > 100000:
        return f"{amount:,.0f}"
    return f"{amount:,.2f}"


def get_live_rates() -> dict:
    """
    Fetches real-time daily spot exchange rates relative to USD.
    Falls back to cached / standard rates if network is unavailable.
    """
    now = time.time()
    # Cache valid for 12 hours
    if now - _RATES_CACHE["timestamp"] < 43200 and _RATES_CACHE["timestamp"] > 0:
        return _RATES_CACHE["rates"]

    try:
        req = urllib.request.Request(
            "https://open.er-api.com/v6/latest/USD",
            headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=3.5) as response:
            data = json.loads(response.read().decode())
            if data and data.get("result") == "success" and "rates" in data:
                rates = data["rates"]
                for c in ["USD", "ZAR", "EUR", "GBP", "AED", "AUD", "CAD", "CNY", "JPY"]:
                    if c in rates:
                        _RATES_CACHE["rates"][c] = float(rates[c])
                _RATES_CACHE["timestamp"] = now
    except Exception:
        pass

    return _RATES_CACHE["rates"]


def get_exchange_rate(from_curr: str, to_curr: str) -> float:
    """Calculates cross-currency spot rate from_curr -> to_curr."""
    rates = get_live_rates()
    from_usd = rates.get(from_curr.upper(), 1.0)
    to_usd = rates.get(to_curr.upper(), 1.0)
    if from_usd <= 0:
        return 1.0
    return to_usd / from_usd


def format_converted_price(amount: float, from_curr: str, to_curr: str) -> str:
    """Formats converted price with original in brackets for engineering transparency."""
    if to_curr == "Document Default" or from_curr.upper() == to_curr.upper():
        sym = CURRENCY_SYMBOLS.get(from_curr.upper(), from_curr)
        return f"{sym}{_fmt_price_number(amount)}"

    rate = get_exchange_rate(from_curr, to_curr)
    converted = amount * rate
    to_sym = CURRENCY_SYMBOLS.get(to_curr.upper(), to_curr)
    from_sym = CURRENCY_SYMBOLS.get(from_curr.upper(), from_curr)

    return f"{to_sym}{_fmt_price_number(converted)} [Orig: {from_sym}{_fmt_price_number(amount)} @ {rate:.4f}]"


def _currency_symbol_from_raw(price_raw: str | None) -> str | None:
    """Best-effort extraction of a currency symbol from raw price text like '$1,104,910'."""
    if not price_raw:
        return None
    for sym in ["£", "€", "¥", "AED ", "A$", "C$", "R", "$"]:
        if price_raw.strip().startswith(sym):
            return sym
    return None


def get_vendor_price_details(price_amount: float, price_currency: str | None, price_raw: str | None, preferred_currency: str = "Document Default") -> dict:
    """Returns a dict with price details for leaderboard display.

    Target currency (to_curr):
      - preferred_currency if explicitly selected by the user
      - otherwise "USD" (system default when no currency is used in the Specification)

    Source currency (from_curr):
      - price_currency if detected from the vendor offer
      - otherwise inferred from price_raw symbol (e.g. '$', '£', '¥')
      - otherwise "USD"

    Returns:
        dict with keys:
          - default_price_str: price in target currency (symbol + amount, no brackets)
          - original_currency: ISO code of the vendor's quoted currency
          - roe: rate of exchange applied (1.0 if same currency)
          - original_amount: the original quoted amount
          - original_symbol: the currency symbol of the vendor's quoted currency
    """
    # --- Resolve target currency (always a real ISO code, default USD) ---
    to_curr = (preferred_currency or "Document Default").strip()
    if to_curr.upper() == "DOCUMENT DEFAULT":
        to_curr = "USD"

    # --- Resolve source currency (default USD if undetectable) ---
    from_curr = (price_currency or "Document Default").strip()
    from_sym = CURRENCY_SYMBOLS.get(from_curr.upper(), from_curr) if from_curr.upper() != "DOCUMENT DEFAULT" else None
    if from_curr.upper() == "DOCUMENT DEFAULT":
        inferred = _currency_symbol_from_raw(price_raw)
        if inferred:
            # Map symbol back to ISO code
            symbol_to_iso = {"$": "USD", "£": "GBP", "€": "EUR", "¥": "JPY", "R": "ZAR", "AED": "AED", "A$": "AUD", "C$": "CAD"}
            from_curr = symbol_to_iso.get(inferred.strip(), "USD")
            from_sym = inferred
        else:
            from_curr = "USD"
            from_sym = "$"

    # Resolve symbols for display
    to_sym = CURRENCY_SYMBOLS.get(to_curr.upper(), to_curr)

    # If price_amount is None, return minimal info
    if price_amount is None:
        return {
            "default_price_str": price_raw if price_raw else "—",
            "original_currency": from_curr,
            "roe": 1.0,
            "original_amount": None,
            "original_symbol": from_sym,
        }

    # If same currency: show symbol + amount only (no brackets)
    if from_curr.upper() == to_curr.upper():
        return {
            "default_price_str": f"{from_sym}{price_amount:,.0f}",
            "original_currency": from_curr,
            "roe": 1.0,
            "original_amount": price_amount,
            "original_symbol": from_sym,
        }

    # Perform conversion to target currency
    try:
        rate = get_exchange_rate(from_curr, to_curr)
        converted = price_amount * rate
        return {
            "default_price_str": f"{to_sym}{_fmt_price_number(converted)}",
            "original_currency": from_curr,
            "roe": rate,
            "original_amount": price_amount,
            "original_symbol": from_sym,
        }
    except Exception:
        # Fallback: show original currency symbol + amount
        return {
            "default_price_str": f"{from_sym}{price_amount:,.0f}",
            "original_currency": from_curr,
            "roe": 1.0,
            "original_amount": price_amount,
            "original_symbol": from_sym,
        }


def format_vendor_quoted_price(price_amount: float, price_currency: str | None, price_raw: str | None, preferred_currency: str = "Document Default") -> str:
    """Formats a vendor quoted price, always normalized to a single target currency.

    Target currency (to_curr):
      - preferred_currency if explicitly selected by the user
      - otherwise "USD" (system default when no currency is used in the Specification)

    Source currency (from_curr):
      - price_currency if detected from the vendor offer
      - otherwise inferred from price_raw symbol (e.g. '$', '£', '¥')
      - otherwise "USD"

    Display:
      - If from_curr == to_curr: symbol + amount only (no brackets)
      - If different: converted_amount [Orig: original_amount @ rate]
      - Falls back to price_raw if amount is not available.
    """
    if price_amount is None:
        return price_raw if price_raw else "—"

    # --- Resolve target currency (always a real ISO code, default USD) ---
    to_curr = (preferred_currency or "Document Default").strip()
    if to_curr.upper() == "DOCUMENT DEFAULT":
        to_curr = "USD"

    # --- Resolve source currency (default USD if undetectable) ---
    from_curr = (price_currency or "Document Default").strip()
    if from_curr.upper() == "DOCUMENT DEFAULT":
        inferred = _currency_symbol_from_raw(price_raw)
        if inferred:
            # Map symbol back to ISO code
            symbol_to_iso = {"$": "USD", "£": "GBP", "€": "EUR", "¥": "JPY", "R": "ZAR", "AED": "AED", "A$": "AUD", "C$": "CAD"}
            from_curr = symbol_to_iso.get(inferred.strip(), "USD")
        else:
            from_curr = "USD"

    # Resolve symbols for display
    from_sym = CURRENCY_SYMBOLS.get(from_curr.upper(), from_curr)
    to_sym = CURRENCY_SYMBOLS.get(to_curr.upper(), to_curr)

    # If same currency: show symbol + amount only (no brackets)
    if from_curr.upper() == to_curr.upper():
        return f"{from_sym}{price_amount:,.0f}"

    # Perform conversion to target currency
    try:
        rate = get_exchange_rate(from_curr, to_curr)
        converted = price_amount * rate
        return f"{to_sym}{_fmt_price_number(converted)} [Orig: {from_sym}{price_amount:,.0f} @ {rate:.4f}]"
    except Exception:
        # Fallback: show original currency symbol + amount
        return f"{from_sym}{price_amount:,.0f}"
