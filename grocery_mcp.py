#!/usr/bin/env python3
"""Schlanke Bridge zu swissgroceries-mcp (Quelle A: CH-Supermärkte/Wochenaktionen).

Startet den MCP-Server per stdio (JSON-RPC), führt Abfragen aus und beendet
den Node-Prozess danach wieder. Keine LLM-Aufrufe, keine neuen Python-Pakete.
"""

from __future__ import annotations

import json
import logging
import os
import selectors
import subprocess
import time
from pathlib import Path
from typing import Any

from models import ExtractedOffer

log = logging.getLogger("price-agent")

BASE_DIR = Path("/opt/price-agent")
DEFAULT_MCP_DIR = BASE_DIR / "mcp-groceries"
DEFAULT_SERVER = (
    DEFAULT_MCP_DIR / "node_modules" / "@nicktcode" / "swissgroceries-mcp" / "dist" / "index.js"
)

# Nur Ketten, die der MCP-Server kennt
KNOWN_STORES = {"migros", "coop", "aldi", "denner", "lidl", "volgshop", "ottos", "coopcity"}


def _server_command() -> list[str]:
    cmd = os.environ.get("SWISSGROCERIES_MCP_CMD")
    if cmd:
        return cmd.split()
    server = Path(os.environ.get("SWISSGROCERIES_MCP_SERVER", str(DEFAULT_SERVER)))
    return ["node", str(server)]


class MCPClient:
    def __init__(self, command: list[str], timeout: float = 60.0):
        self.command = command
        self.timeout = timeout
        self.proc: subprocess.Popen[str] | None = None
        self._next_id = 1

    def __enter__(self) -> "MCPClient":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def start(self) -> None:
        self.proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._initialize()

    def close(self) -> None:
        proc = self.proc
        self.proc = None
        if not proc:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass

    def _send(self, msg: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise RuntimeError("MCP-Prozess nicht gestartet")
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _read_message(self, deadline: float) -> dict[str, Any] | None:
        if not self.proc or not self.proc.stdout:
            return None
        sel = selectors.DefaultSelector()
        sel.register(self.proc.stdout, selectors.EVENT_READ)
        try:
            while time.monotonic() < deadline:
                remaining = max(0.0, deadline - time.monotonic())
                events = sel.select(timeout=min(1.0, remaining))
                if not events:
                    # Prozess abgestürzt?
                    if self.proc.poll() is not None:
                        return None
                    continue
                line = self.proc.stdout.readline()
                if not line:
                    if self.proc.poll() is not None:
                        return None
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    # Nicht-JSON-Zeilen ignorieren (sollten nicht auf stdout sein)
                    continue
            return None
        finally:
            sel.unregister(self.proc.stdout)
            sel.close()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

        deadline = time.monotonic() + self.timeout
        while True:
            resp = self._read_message(deadline)
            if resp is None:
                raise TimeoutError(f"Timeout/EOF bei MCP-Request '{method}'")
            # Notifications/andere Antworten ignorieren
            if resp.get("id") != req_id:
                continue
            if "error" in resp:
                raise RuntimeError(f"MCP-Fehler ({method}): {resp['error']}")
            return resp.get("result", {})

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def _initialize(self) -> None:
        self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "price-agent", "version": "1.0"},
            },
        )
        self.notify("notifications/initialized")

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        # MCP tool result: {content: [{type:"text", text:"..."}], isError?:bool}
        if result.get("isError"):
            text = _content_text(result)
            raise RuntimeError(f"Tool '{name}' Fehler: {text[:500]}")
        text = _content_text(result)
        if not text:
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"_text": text}


def _content_text(result: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in result.get("content", []) or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text", "")))
    return "\n".join(parts).strip()


def _size_from_product(product: dict[str, Any]) -> tuple[float, str]:
    size = product.get("size") or {}
    value = size.get("value")
    unit = size.get("unit")
    if isinstance(value, (int, float)) and value > 0 and isinstance(unit, str):
        unit = unit.lower()
        if unit in {"piece", "kg", "g", "l", "ml", "m", "cm", "mm"}:
            return float(value), unit
    return 1.0, "piece"


def _name_from_product(product: dict[str, Any]) -> str:
    name = str(product.get("name") or "").strip()
    brand = str(product.get("brand") or "").strip()
    size = product.get("size") or {}
    size_val = size.get("value")
    size_unit = size.get("unit")
    parts: list[str] = []
    if brand and brand.lower() not in name.lower():
        parts.append(brand)
    parts.append(name or "Unbekanntes Produkt")
    if isinstance(size_val, (int, float)) and isinstance(size_unit, str):
        parts.append(f"{size_val:g}{size_unit}")
    return " ".join(p for p in parts if p).strip()


def _shop_name(chain: str) -> str:
    names = {
        "migros": "Migros",
        "coop": "Coop",
        "aldi": "Aldi",
        "denner": "Denner",
        "lidl": "Lidl",
        "volgshop": "Volg",
        "ottos": "Otto's",
        "coopcity": "Coop City",
    }
    return names.get(chain.lower(), chain)


def _map_product(product: dict[str, Any]) -> ExtractedOffer | None:
    if not isinstance(product, dict):
        return None
    price_obj = product.get("price") or {}
    price = price_obj.get("current")
    if not isinstance(price, (int, float)) or price <= 0:
        return None
    chain = str(product.get("chain") or "").strip().lower()
    qty, unit = _size_from_product(product)
    url = str(product.get("productUrl") or "").strip()
    return ExtractedOffer(
        shop=_shop_name(chain) if chain else "Unbekannt",
        product_name=_name_from_product(product),
        price_chf=float(price),
        quantity_value=qty,
        quantity_unit=unit,  # type: ignore[arg-type]
        url=url,
    )


def _map_promotion(promo: dict[str, Any]) -> ExtractedOffer | None:
    if not isinstance(promo, dict):
        return None
    price_obj = promo.get("price") or {}
    price = price_obj.get("current")
    if not isinstance(price, (int, float)) or price <= 0:
        return None
    chain = str(promo.get("chain") or "").strip().lower()
    size = promo.get("size") or {}
    value = size.get("value")
    unit = size.get("unit")
    if isinstance(value, (int, float)) and value > 0 and isinstance(unit, str) and unit.lower() in {"piece", "kg", "g", "l", "ml", "m", "cm", "mm"}:
        qty, qty_unit = float(value), unit.lower()
    else:
        qty, qty_unit = 1.0, "piece"
    name = str(promo.get("productName") or "").strip() or "Unbekanntes Angebot"
    brand = str(promo.get("brand") or "").strip()
    if brand and brand.lower() not in name.lower():
        name = f"{brand} {name}"
    if isinstance(value, (int, float)) and isinstance(unit, str):
        name = f"{name} {value:g}{unit}"
    url = str(promo.get("productUrl") or "").strip()
    return ExtractedOffer(
        shop=_shop_name(chain) if chain else "Unbekannt",
        product_name=name,
        price_chf=float(price),
        quantity_value=qty,
        quantity_unit=qty_unit,  # type: ignore[arg-type]
        url=url,
    )


def query_grocery_offers_detailed(
    query: str,
    stores: list[str],
    *,
    timeout: float = 60.0,
    include_promotions: bool = True,
    limit: int = 20,
) -> tuple[list[ExtractedOffer], dict[str, dict[str, Any]]]:
    """Fragt swissgroceries-mcp ab und liefert (offers, store_statuses).

    store_statuses: {chain: {"ok": bool, "error": str, "offers": int}}
    """
    chains = [s.strip().lower() for s in stores if s and s.strip().lower() in KNOWN_STORES]
    seen: set[str] = set()
    chains = [c for c in chains if not (c in seen or seen.add(c))]
    statuses: dict[str, dict[str, Any]] = {c: {"ok": False, "error": "", "offers": 0} for c in chains}
    if not chains:
        return [], statuses

    command = _server_command()
    server_path = Path(command[-1]) if command else None
    if server_path and server_path.suffix == ".js" and not server_path.exists():
        msg = f"swissgroceries-mcp nicht gefunden ({server_path})"
        log.warning("%s – Quelle A übersprungen.", msg)
        for c in chains:
            statuses[c]["error"] = msg
        return [], statuses

    offers: list[ExtractedOffer] = []
    try:
        with MCPClient(command, timeout=timeout) as client:
            # 1) Produktsuche
            try:
                result = client.call_tool(
                    "search_products",
                    {"query": query, "chains": chains, "limit": limit},
                )
                by_chain = result.get("byChain") or {}
                errors = {(e.get("chain") or "").lower(): (e.get("reason") or e.get("code") or "error")
                          for e in (result.get("errors") or []) if isinstance(e, dict)}
                for chain in chains:
                    chain_err = errors.get(chain)
                    products = by_chain.get(chain)
                    if chain_err:
                        statuses[chain]["ok"] = False
                        statuses[chain]["error"] = str(chain_err)
                    else:
                        # Kette hat geantwortet (auch leere Liste = ok)
                        statuses[chain]["ok"] = True
                        statuses[chain]["error"] = ""
                    if isinstance(products, list):
                        for product in products:
                            mapped = _map_product(product)
                            if mapped:
                                offers.append(mapped)
                                statuses.setdefault(chain, {"ok": True, "error": "", "offers": 0})
                                statuses[chain]["offers"] += 1
            except Exception as exc:
                log.warning("grocery_mcp search_products fehlgeschlagen (%s): %s", query, exc)
                for c in chains:
                    statuses[c]["error"] = str(exc)[:300]

            # 2) Promotions/Aktionen
            if include_promotions:
                try:
                    promos = client.call_tool(
                        "get_promotions",
                        {"chains": chains, "query": query},
                    )
                    promo_list: list[Any]
                    if isinstance(promos, list):
                        promo_list = promos
                    elif isinstance(promos, dict) and isinstance(promos.get("promotions"), list):
                        promo_list = promos["promotions"]
                    elif isinstance(promos, dict) and isinstance(promos.get("results"), list):
                        promo_list = promos["results"]
                    else:
                        promo_list = []
                    for promo in promo_list:
                        mapped = _map_promotion(promo)
                        if mapped:
                            offers.append(mapped)
                            c = str(promo.get("chain") or "").lower()
                            if c in statuses:
                                statuses[c]["offers"] += 1
                    # promotions call succeeded -> mark chains without explicit search error as ok
                    for c in chains:
                        if not statuses[c]["error"]:
                            statuses[c]["ok"] = True
                except Exception as exc:
                    log.warning("grocery_mcp get_promotions fehlgeschlagen (%s): %s", query, exc)
                    # don't mark as failed if search already succeeded
    except FileNotFoundError:
        msg = f"Node/MCP nicht verfügbar ({command})"
        log.warning("%s – Quelle A übersprungen.", msg)
        for c in chains:
            statuses[c]["error"] = msg
    except Exception as exc:
        log.warning("grocery_mcp fehlgeschlagen (%s): %s", query, exc)
        for c in chains:
            statuses[c]["error"] = str(exc)[:300]

    offers = [o for o in offers if o.price_chf > 0]
    log.info("grocery_mcp: %d Angebote für '%s' (%s)", len(offers), query, ",".join(chains))
    return offers, statuses


def query_grocery_offers(
    query: str,
    stores: list[str],
    *,
    timeout: float = 60.0,
    include_promotions: bool = True,
    limit: int = 20,
) -> list[ExtractedOffer]:
    """Kompatibler Wrapper."""
    offers, _ = query_grocery_offers_detailed(
        query, stores, timeout=timeout, include_promotions=include_promotions, limit=limit
    )
    return offers


def health_check(chains: list[str] | None = None, timeout: float = 30.0) -> dict[str, Any]:
    """Führt health_check-Tool aus (für Setup/Diagnose)."""
    command = _server_command()
    args: dict[str, Any] = {"timeoutMs": int(timeout * 1000)}
    if chains:
        args["chains"] = [c for c in chains if c in KNOWN_STORES]
    with MCPClient(command, timeout=timeout + 10) as client:
        return client.call_tool("health_check", args)
