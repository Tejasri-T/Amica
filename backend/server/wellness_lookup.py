"""
Amica — Wellness Lookup & Domain Adapter Layer
Encapsulates regional nutrition routing (IFCT -> USDA / country-filtered Open Food Facts),
deterministic meal nutrition calculation, NIH/MedlinePlus + versioned condition rules,
Open-Meteo weather/air-quality adapters, and Compendium of Physical Activities MET lookup.
Never exposes raw external API callers directly to the LLM.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from pathlib import Path
from typing import Any, Optional

from database import (
    create_meal_calculation_draft,
    resolve_user_region,
)
from external_services import ExternalServiceClient, get_external_client

DATA_DIR = Path(__file__).resolve().parent / "data"

_REGIONAL_FOODS_CACHE: dict[str, dict[str, Any]] = {}
_CONDITION_RULES_CACHE: Optional[dict[str, Any]] = None


def _load_regional_foods(country_code: Optional[str]) -> list[dict[str, Any]]:
    """Load curated regional food dataset for `country_code` if available."""
    code = (country_code or "IN").strip().upper()
    if code not in _REGIONAL_FOODS_CACHE:
        path = DATA_DIR / f"regional_foods_{code.lower()}.json"
        if not path.exists():
            _REGIONAL_FOODS_CACHE[code] = {"foods": []}
        else:
            with path.open("r", encoding="utf-8") as fh:
                _REGIONAL_FOODS_CACHE[code] = json.load(fh)
    return list(_REGIONAL_FOODS_CACHE[code].get("foods") or [])


def load_condition_rules() -> dict[str, Any]:
    """Load the versioned deterministic condition_rules.json ruleset."""
    global _CONDITION_RULES_CACHE
    if _CONDITION_RULES_CACHE is None:
        path = DATA_DIR / "condition_rules.json"
        with path.open("r", encoding="utf-8") as fh:
            _CONDITION_RULES_CACHE = json.load(fh)
    return _CONDITION_RULES_CACHE


def _normalize_food_text(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _singularize_food_token(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 3 and tok.endswith("es") and tok[-3] in ("s", "x", "z", "h"):
        return tok[:-2]
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok


def _tokenize_food(text: str) -> list[str]:
    norm = _normalize_food_text(text)
    if not norm:
        return []
    return [_singularize_food_token(t) for t in norm.split() if t]


def _match_regional_food(query: str, country_code: Optional[str]) -> Optional[dict[str, Any]]:
    """Fuzzy/token-normalized match against regional_foods_{country_code}.json."""
    foods = _load_regional_foods(country_code)
    if not foods:
        return None

    q_norm = _normalize_food_text(query)
    q_tokens = _tokenize_food(query)
    if not q_norm or not q_tokens:
        return None
    q_stem = " ".join(q_tokens)

    best_score = 0.0
    best_item: Optional[dict[str, Any]] = None

    for item in foods:
        candidates = [item.get("name", ""), *(item.get("aliases") or [])]
        for cand in candidates:
            c_norm = _normalize_food_text(str(cand))
            c_tokens = _tokenize_food(str(cand))
            if not c_norm or not c_tokens:
                continue
            c_stem = " ".join(c_tokens)

            if q_norm == c_norm or q_stem == c_stem:
                return item

            score = 0.0
            q_set = set(q_tokens)
            c_set = set(c_tokens)
            overlap = len(q_set & c_set) / max(1, len(q_set | c_set))
            ratio = difflib.SequenceMatcher(None, q_stem, c_stem).ratio()

            if q_stem in c_stem and len(q_stem) / max(1, len(c_stem)) >= 0.5:
                score = max(0.84, ratio)
            elif c_stem in q_stem and len(c_stem) / max(1, len(q_stem)) >= 0.55:
                score = max(0.84, ratio)
            elif overlap > 0:
                score = max(overlap * 0.92, ratio)
            else:
                score = ratio

            if score > best_score:
                best_score = score
                best_item = item

    if best_score >= 0.72:
        return best_item
    return None


def _passes_macro_sanity_check(per_100g: dict[str, float]) -> bool:
    """Reject corrupted crowdsourced nutrition entries via Atwater calorie consistency check."""
    cal = float(per_100g.get("calories", 0.0) or 0.0)
    p = float(per_100g.get("protein_g", 0.0) or 0.0)
    c = float(per_100g.get("carbs_g", 0.0) or 0.0)
    f = float(per_100g.get("fat_g", 0.0) or 0.0)

    if cal < 0 or p < 0 or c < 0 or f < 0:
        return False
    if cal > 950:
        return False
    if (p + c + f) > 105.0:
        return False

    expected_cal = 4.0 * p + 4.0 * c + 9.0 * f
    if expected_cal > 25.0 and cal <= 0.0:
        return False
    if expected_cal > 0.0 or cal > 0.0:
        tolerance = max(80.0, 0.45 * max(cal, expected_cal))
        if abs(cal - expected_cal) > tolerance:
            return False
    return True


def _parse_off_product(
    product: dict[str, Any],
    *,
    region_applied: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """Convert an Open Food Facts product payload into normalized schema if macros pass sanity check."""
    nutriments = product.get("nutriments") or {}
    cal = nutriments.get("energy-kcal_100g")
    if cal is None and nutriments.get("energy_100g") is not None:
        cal = float(nutriments["energy_100g"]) / 4.184

    per_100g = {
        "calories": round(float(cal or 0.0), 1),
        "protein_g": round(float(nutriments.get("proteins_100g") or 0.0), 1),
        "carbs_g": round(float(nutriments.get("carbohydrates_100g") or 0.0), 1),
        "fat_g": round(float(nutriments.get("fat_100g") or 0.0), 1),
        "fiber_g": round(float(nutriments.get("fiber_100g") or 0.0), 1),
        "sodium_mg": round(float(nutriments.get("sodium_100g") or 0.0) * 1000.0, 1),
        "sugar_g": round(float(nutriments.get("sugars_100g") or 0.0), 1),
    }
    if not _passes_macro_sanity_check(per_100g):
        return None

    serving_qty = float(product.get("serving_quantity") or 100.0)
    if serving_qty <= 0 or serving_qty > 1000:
        serving_qty = 100.0
    serving_label = str(product.get("serving_size") or f"{int(serving_qty)} g").strip()

    allergens: list[str] = []
    for tag in product.get("allergens_tags") or []:
        clean_tag = str(tag).split(":", 1)[-1].replace("-", " ").strip().lower()
        if clean_tag and clean_tag not in allergens:
            allergens.append(clean_tag)

    name = str(product.get("product_name") or product.get("generic_name") or "").strip()
    if not name:
        return None

    return {
        "found": True,
        "food_name": name,
        "entry_type": "packaged_product",
        "is_estimate": False,
        "preparation_notes": "Packaged product nutrition label per 100 g via Open Food Facts.",
        "source": "open_food_facts",
        "default_serving_g": round(serving_qty, 1),
        "serving_label": serving_label,
        "per_100g": per_100g,
        "allergens": allergens,
        "region_applied": region_applied,
    }


def _lookup_open_food_facts(
    query: str,
    *,
    barcode: Optional[str],
    off_country_tag: Optional[str],
    region_applied: dict[str, Any],
    client: ExternalServiceClient,
) -> Optional[dict[str, Any]]:
    """Query Open Food Facts v2 by barcode or country-filtered search with global fallback."""
    if barcode and str(barcode).strip():
        clean_code = re.sub(r"\s+", "", str(barcode).strip())
        res = client.get_json(
            "open_food_facts",
            f"https://world.openfoodfacts.org/api/v2/product/{clean_code}.json",
        )
        if res["ok"] and isinstance(res["data"], dict):
            product = res["data"].get("product")
            if isinstance(product, dict):
                parsed = _parse_off_product(product, region_applied=region_applied)
                if parsed is not None:
                    return parsed

    clean_q = (query or "").strip()
    if not clean_q:
        return None

    search_params_list: list[dict[str, Any]] = []
    if off_country_tag:
        search_params_list.append(
            {
                "search_terms": clean_q,
                "countries_tags_en": off_country_tag,
                "page_size": 5,
                "fields": "product_name,generic_name,nutriments,allergens_tags,serving_size,serving_quantity",
            }
        )
    search_params_list.append(
        {
            "search_terms": clean_q,
            "page_size": 5,
            "fields": "product_name,generic_name,nutriments,allergens_tags,serving_size,serving_quantity",
        }
    )

    for params in search_params_list:
        res = client.get_json(
            "open_food_facts",
            "https://world.openfoodfacts.org/api/v2/search",
            params=params,
        )
        if not res["ok"] or not isinstance(res["data"], dict):
            continue
        products = res["data"].get("products") or []
        for product in products:
            if not isinstance(product, dict):
                continue
            parsed = _parse_off_product(product, region_applied=region_applied)
            if parsed is not None:
                return parsed

    return None


def _lookup_usda_fdc(
    query: str,
    *,
    region_applied: dict[str, Any],
    client: ExternalServiceClient,
) -> Optional[dict[str, Any]]:
    """Query USDA FoodData Central when `USDA_FDC_API_KEY` is configured."""
    api_key = (os.getenv("USDA_FDC_API_KEY") or "").strip()
    if not api_key:
        return None
    clean_q = (query or "").strip()
    if not clean_q:
        return None

    res = client.get_json(
        "usda_fdc",
        "https://api.nal.usda.gov/fdc/v2/foods/search",
        params={"api_key": api_key, "query": clean_q, "pageSize": 3},
    )
    if not res["ok"] or not isinstance(res["data"], dict):
        return None

    foods = res["data"].get("foods") or []
    for food in foods:
        if not isinstance(food, dict):
            continue
        nutrients: dict[str, float] = {}
        for n in food.get("foodNutrients") or []:
            if not isinstance(n, dict):
                continue
            nid = n.get("nutrientId")
            nname = str(n.get("nutrientName") or "").lower()
            val = float(n.get("value") or 0.0)
            if nid == 1008 or nname == "energy":
                if str(n.get("unitName") or "").upper() in ("KCAL", ""):
                    nutrients["calories"] = val
            elif nid == 1003 or "protein" in nname:
                nutrients["protein_g"] = val
            elif nid == 1005 or "carbohydrate" in nname:
                nutrients["carbs_g"] = val
            elif nid == 1004 or "total lipid" in nname:
                nutrients["fat_g"] = val
            elif nid == 1079 or "fiber" in nname:
                nutrients["fiber_g"] = val
            elif nid == 1093 or "sodium" in nname:
                nutrients["sodium_mg"] = val
            elif nid == 2000 or "sugars, total" in nname:
                nutrients["sugar_g"] = val

        per_100g = {
            "calories": round(nutrients.get("calories", 0.0), 1),
            "protein_g": round(nutrients.get("protein_g", 0.0), 1),
            "carbs_g": round(nutrients.get("carbs_g", 0.0), 1),
            "fat_g": round(nutrients.get("fat_g", 0.0), 1),
            "fiber_g": round(nutrients.get("fiber_g", 0.0), 1),
            "sodium_mg": round(nutrients.get("sodium_mg", 0.0), 1),
            "sugar_g": round(nutrients.get("sugar_g", 0.0), 1),
        }
        if not _passes_macro_sanity_check(per_100g):
            continue

        serving_g = float(food.get("servingSize") or 100.0)
        if serving_g <= 0:
            serving_g = 100.0
        desc = str(food.get("description") or clean_q).strip()
        return {
            "found": True,
            "food_name": desc,
            "entry_type": "ingredient",
            "is_estimate": False,
            "preparation_notes": "Reference per-100 g values from USDA FoodData Central.",
            "source": "usda_fdc",
            "default_serving_g": round(serving_g, 1),
            "serving_label": f"{int(serving_g)} g",
            "per_100g": per_100g,
            "allergens": [],
            "region_applied": region_applied,
        }
    return None


def lookup_food_nutrition_data(
    query: str,
    *,
    is_packaged: bool = False,
    barcode: Optional[str] = None,
    country_code: Optional[str] = "IN",
    off_country_tag: Optional[str] = "india",
    cuisine_region: str = "indian",
    client: Optional[ExternalServiceClient] = None,
) -> dict[str, Any]:
    """
    Route nutrition lookup internally:
    - Packaged/barcode -> Open Food Facts (country-filtered -> global, with macro sanity check)
    - Whole/cooked -> regional_foods_<country>.json -> USDA FoodData Central (if key configured) -> estimate_required
    """
    esc = client or get_external_client()
    eff_country = (country_code or "IN").strip().upper()
    eff_off_tag = (off_country_tag or "").strip().lower() or None
    region_applied = {
        "country_code": eff_country,
        "off_country_tag": eff_off_tag,
        "cuisine_region": cuisine_region or "general",
    }

    if is_packaged or (barcode and str(barcode).strip()):
        off_hit = _lookup_open_food_facts(
            query,
            barcode=barcode,
            off_country_tag=eff_off_tag,
            region_applied=region_applied,
            client=esc,
        )
        if off_hit is not None:
            return off_hit
        return {
            "found": False,
            "food_name": (query or barcode or "").strip(),
            "entry_type": "packaged_product",
            "is_estimate": True,
            "preparation_notes": "Packaged product not found or failed macro sanity verification.",
            "source": "estimate_required",
            "default_serving_g": 100.0,
            "serving_label": "100 g",
            "per_100g": {
                "calories": 0.0,
                "protein_g": 0.0,
                "carbs_g": 0.0,
                "fat_g": 0.0,
                "fiber_g": 0.0,
                "sodium_mg": 0.0,
                "sugar_g": 0.0,
            },
            "allergens": [],
            "region_applied": region_applied,
        }

    regional_hit = _match_regional_food(query, eff_country)
    if regional_hit is not None:
        entry_type = regional_hit.get("entry_type", "ingredient")
        return {
            "found": True,
            "food_name": regional_hit["name"],
            "entry_type": entry_type,
            "is_estimate": entry_type == "prepared_dish",
            "preparation_notes": regional_hit.get("preparation_notes"),
            "source": "regional_table",
            "default_serving_g": float(regional_hit.get("default_serving_g") or 100.0),
            "serving_label": regional_hit.get("serving_label") or "100 g",
            "per_100g": dict(regional_hit.get("per_100g") or {}),
            "allergens": list(regional_hit.get("allergens") or []),
            "region_applied": region_applied,
        }

    usda_hit = _lookup_usda_fdc(query, region_applied=region_applied, client=esc)
    if usda_hit is not None:
        return usda_hit

    return {
        "found": False,
        "food_name": (query or "").strip(),
        "entry_type": "unknown",
        "is_estimate": True,
        "preparation_notes": "Food not found in local regional table or USDA; provide explicit estimate caveat.",
        "source": "estimate_required",
        "default_serving_g": 100.0,
        "serving_label": "100 g",
        "per_100g": {
            "calories": 0.0,
            "protein_g": 0.0,
            "carbs_g": 0.0,
            "fat_g": 0.0,
            "fiber_g": 0.0,
            "sodium_mg": 0.0,
            "sugar_g": 0.0,
        },
        "allergens": [],
        "region_applied": region_applied,
    }


def calculate_meal_nutrition_data(
    *,
    user_id: str = "default_user",
    items: list[dict[str, Any]],
    meal_name: Optional[str] = None,
    meal_type: str = "snack",
    client: Optional[ExternalServiceClient] = None,
) -> dict[str, Any]:
    """Deterministically sum calories & macros across items and persist an expiring calculation draft."""
    region = resolve_user_region(user_id=user_id)
    country_code = region.get("country_code") or "IN"
    off_country_tag = region.get("off_country_tag") or "india"
    cuisine_region = region.get("cuisine_region") or "indian"

    totals = {
        "calories": 0.0,
        "protein_g": 0.0,
        "carbs_g": 0.0,
        "fat_g": 0.0,
        "fiber_g": 0.0,
        "sodium_mg": 0.0,
        "sugar_g": 0.0,
    }
    item_breakdowns: list[dict[str, Any]] = []
    ingredients: list[str] = []
    unresolved_items: list[str] = []
    has_estimates = False

    for raw_item in items or []:
        if not isinstance(raw_item, dict):
            continue
        query = str(raw_item.get("query") or raw_item.get("name") or "").strip()
        if not query:
            continue
        quantity = float(raw_item.get("quantity") or 1.0)
        if quantity <= 0:
            quantity = 1.0
        explicit_grams = raw_item.get("grams")
        is_packaged = bool(raw_item.get("is_packaged", False))
        barcode = raw_item.get("barcode")

        # Support direct macro overrides only if explicitly provided on miss
        if raw_item.get("per_100g") and isinstance(raw_item["per_100g"], dict):
            lookup = {
                "found": True,
                "food_name": query,
                "entry_type": raw_item.get("entry_type", "prepared_dish"),
                "is_estimate": True,
                "preparation_notes": raw_item.get("preparation_notes") or "Caller-provided estimate.",
                "source": "estimate_provided",
                "default_serving_g": float(raw_item.get("serving_g") or 100.0),
                "serving_label": raw_item.get("serving_label") or "serving",
                "per_100g": raw_item["per_100g"],
                "allergens": list(raw_item.get("allergens") or []),
            }
        else:
            lookup = lookup_food_nutrition_data(
                query,
                is_packaged=is_packaged,
                barcode=barcode,
                country_code=country_code,
                off_country_tag=off_country_tag,
                cuisine_region=cuisine_region,
                client=client,
            )

        if not lookup["found"]:
            unresolved_items.append(query)
            item_breakdowns.append(
                {
                    "query": query,
                    "found": False,
                    "source": lookup["source"],
                    "quantity": quantity,
                    "assumed_grams": 0.0,
                    "calories": 0.0,
                    "protein_g": 0.0,
                    "carbs_g": 0.0,
                    "fat_g": 0.0,
                    "fiber_g": 0.0,
                }
            )
            continue

        if lookup.get("is_estimate"):
            has_estimates = True

        assumed_grams = (
            float(explicit_grams) * quantity
            if explicit_grams is not None and float(explicit_grams) > 0
            else float(lookup["default_serving_g"]) * quantity
        )
        factor = assumed_grams / 100.0
        p100 = lookup["per_100g"]

        item_macros = {
            "calories": round(float(p100.get("calories", 0.0)) * factor, 1),
            "protein_g": round(float(p100.get("protein_g", 0.0)) * factor, 1),
            "carbs_g": round(float(p100.get("carbs_g", 0.0)) * factor, 1),
            "fat_g": round(float(p100.get("fat_g", 0.0)) * factor, 1),
            "fiber_g": round(float(p100.get("fiber_g", 0.0)) * factor, 1),
            "sodium_mg": round(float(p100.get("sodium_mg", 0.0)) * factor, 1),
            "sugar_g": round(float(p100.get("sugar_g", 0.0)) * factor, 1),
        }
        for k in totals:
            totals[k] = round(totals[k] + item_macros[k], 1)

        ingredients.append(lookup["food_name"])
        item_breakdowns.append(
            {
                "query": query,
                "food_name": lookup["food_name"],
                "found": True,
                "entry_type": lookup["entry_type"],
                "is_estimate": lookup["is_estimate"],
                "preparation_notes": lookup.get("preparation_notes"),
                "source": lookup["source"],
                "quantity": quantity,
                "assumed_grams": round(assumed_grams, 1),
                "serving_label": lookup["serving_label"],
                "allergens": lookup.get("allergens") or [],
                **item_macros,
            }
        )

    rounded_totals = {
        "calories": int(round(totals["calories"])),
        "protein_g": round(totals["protein_g"], 1),
        "carbs_g": round(totals["carbs_g"], 1),
        "fat_g": round(totals["fat_g"], 1),
        "fiber_g": round(totals["fiber_g"], 1),
        "sodium_mg": round(totals["sodium_mg"], 1),
        "sugar_g": round(totals["sugar_g"], 1),
    }
    resolved_meal_name = (meal_name or "").strip() or (
        " + ".join(ingredients[:4]) if ingredients else "Custom Meal"
    )

    draft_payload = {
        "meal_name": resolved_meal_name,
        "meal_type": (meal_type or "snack").strip().lower(),
        "ingredients": ingredients,
        "totals": rounded_totals,
        "items": item_breakdowns,
    }
    calculation_id = create_meal_calculation_draft(user_id=user_id, payload=draft_payload)

    return {
        "calculation_id": calculation_id,
        "meal_name": resolved_meal_name,
        "meal_type": draft_payload["meal_type"],
        "totals": rounded_totals,
        "items": item_breakdowns,
        "ingredients": ingredients,
        "has_estimates": has_estimates,
        "unresolved_items": unresolved_items,
        "region_applied": region,
    }


def _match_condition_rule(query: str) -> tuple[Optional[str], Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """Check ambiguous terms first, then match deterministic condition rules."""
    rules = load_condition_rules()
    q_norm = _normalize_food_text(query)
    if not q_norm:
        return None, None, None

    ambiguous = rules.get("ambiguous_terms") or {}
    if q_norm in ambiguous:
        return None, None, ambiguous[q_norm]

    conditions = rules.get("conditions") or {}
    for cond_key, entry in conditions.items():
        if q_norm == _normalize_food_text(cond_key.replace("_", " ")):
            return cond_key, entry, None
        if q_norm == _normalize_food_text(entry.get("canonical_name", "")):
            return cond_key, entry, None
        for alias in entry.get("aliases") or []:
            if q_norm == _normalize_food_text(str(alias)):
                return cond_key, entry, None

    # Substring fallback for unambiguous multi-word condition phrases
    for cond_key, entry in conditions.items():
        canon = _normalize_food_text(entry.get("canonical_name", ""))
        if canon and (canon in q_norm or q_norm in canon) and len(q_norm) >= 5:
            return cond_key, entry, None
        for alias in entry.get("aliases") or []:
            a_norm = _normalize_food_text(str(alias))
            if a_norm and (a_norm in q_norm or q_norm in a_norm) and len(q_norm) >= 5:
                return cond_key, entry, None

    return None, None, None


def _extract_medlineplus_summary_and_url(data: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Extract clean summary text and URL from MedlinePlus Connect JSON response."""
    feed = data.get("feed") if isinstance(data.get("feed"), dict) else data
    entries = feed.get("entry") if isinstance(feed, dict) else None
    if not isinstance(entries, list) or not entries:
        return None, None

    first = entries[0] if isinstance(entries[0], dict) else {}
    summary_raw = ""
    summary_obj = first.get("summary")
    if isinstance(summary_obj, dict):
        summary_raw = str(summary_obj.get("_value") or summary_obj.get("value") or "")
    elif isinstance(summary_obj, str):
        summary_raw = summary_obj

    summary_clean = re.sub(r"<[^>]+>", " ", summary_raw)
    summary_clean = re.sub(r"\s+", " ", summary_clean).strip() or None

    url: Optional[str] = None
    links = first.get("link")
    if isinstance(links, list) and links and isinstance(links[0], dict):
        url = str(links[0].get("href") or "").strip() or None
    elif isinstance(links, dict):
        url = str(links.get("href") or "").strip() or None
    if not url:
        id_obj = first.get("id")
        if isinstance(id_obj, dict):
            cand = str(id_obj.get("_value") or "").strip()
            if cand.startswith("http"):
                url = cand

    return summary_clean, url


def lookup_health_condition_data(
    query: str,
    *,
    client: Optional[ExternalServiceClient] = None,
) -> dict[str, Any]:
    """
    Normalize a physical health condition using local versioned condition_rules.json
    + NIH Clinical Tables + MedlinePlus Connect JSON. Clarifies ambiguous slang.
    """
    esc = client or get_external_client()
    rules = load_condition_rules()
    rules_version = rules.get("schema_version", "1.0.0")
    clean_q = (query or "").strip()

    if not clean_q:
        return {
            "found": False,
            "needs_clarification": True,
            "clarification_prompt": "Please specify the health condition name.",
            "candidates": [],
            "rules_version": rules_version,
        }

    cond_key, rule_entry, ambiguous_info = _match_condition_rule(clean_q)
    if ambiguous_info is not None:
        return {
            "found": False,
            "needs_clarification": True,
            "query": clean_q,
            "clarification_prompt": ambiguous_info.get("prompt"),
            "candidates": list(ambiguous_info.get("candidates") or []),
            "rules_version": rules_version,
        }

    canonical_name = rule_entry["canonical_name"] if rule_entry else clean_q
    icd10_code: Optional[str] = rule_entry.get("icd10_code") if rule_entry else None

    # Query NIH Clinical Tables for authoritative canonical name and ICD-10-CM code
    nih_res = esc.get_json(
        "nih_clinical_tables",
        "https://clinicaltables.nlm.nih.gov/api/conditions/v3/search",
        params={
            "terms": canonical_name,
            "df": "primary_name,icd10cm_codes,consumer_name",
            "maxList": 3,
        },
    )
    if nih_res["ok"] and isinstance(nih_res["data"], list) and len(nih_res["data"]) >= 4:
        display_rows = nih_res["data"][3]
        if isinstance(display_rows, list) and display_rows:
            top_row = display_rows[0]
            if isinstance(top_row, list) and top_row:
                if not rule_entry and top_row[0]:
                    canonical_name = str(top_row[0]).strip()
                if len(top_row) > 1 and top_row[1]:
                    first_code = str(top_row[1]).split(",")[0].strip()
                    if first_code:
                        icd10_code = first_code

    # Query MedlinePlus Connect JSON using ICD-10-CM (2.16.840.1.113883.6.90)
    summary: Optional[str] = None
    source_url: Optional[str] = None
    if icd10_code:
        mlp_res = esc.get_json(
            "medlineplus_connect",
            "https://connect.medlineplus.gov/service",
            params={
                "mainSearchCriteria.v.cs": "2.16.840.1.113883.6.90",
                "mainSearchCriteria.v.c": icd10_code,
                "knowledgeResponseType": "application/json",
            },
        )
        if mlp_res["ok"] and isinstance(mlp_res["data"], dict):
            summary, source_url = _extract_medlineplus_summary_and_url(mlp_res["data"])

    found = bool(rule_entry or summary or (nih_res["ok"] and icd10_code))
    return {
        "found": found,
        "needs_clarification": False,
        "condition_key": cond_key,
        "canonical_name": canonical_name,
        "icd10_code": icd10_code,
        "summary": summary,
        "source_url": source_url,
        "nutrition_flags": list(rule_entry.get("nutrition_flags") or []) if rule_entry else [],
        "fitness_flags": list(rule_entry.get("fitness_flags") or []) if rule_entry else [],
        "aqi_sensitivity": rule_entry.get("aqi_sensitivity", "normal") if rule_entry else "normal",
        "high_risk_clinical": bool(rule_entry.get("high_risk_clinical", False)) if rule_entry else False,
        "rules_version": rules_version,
        "educational_notice": (
            "Educational reference only — not a medical diagnosis or treatment plan. "
            "Always follow guidance from your qualified healthcare clinician."
        ),
    }


def _geocode_location(
    location: str,
    *,
    client: ExternalServiceClient,
) -> Optional[dict[str, Any]]:
    """Resolve city coordinates via Open-Meteo Geocoding API."""
    clean_location = (location or "").strip()
    if not clean_location:
        return None
    res = client.get_json(
        "open_meteo_geo",
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": clean_location, "count": 1, "format": "json"},
    )
    if not res["ok"] or not isinstance(res["data"], dict):
        return None
    results = res["data"].get("results") or []
    if not results:
        return None
    place = results[0]
    resolved_name = ", ".join(
        part for part in (place.get("name"), place.get("country")) if part
    )
    return {
        "latitude": place["latitude"],
        "longitude": place["longitude"],
        "resolved_name": resolved_name or clean_location,
    }


def fetch_weather_data(
    location: str,
    *,
    client: Optional[ExternalServiceClient] = None,
) -> dict[str, Any]:
    """Fetch current weather via Open-Meteo Geocoding + Forecast using ExternalServiceClient."""
    clean_location = (location or "").strip()
    if not clean_location:
        return {
            "available": False,
            "location": "",
            "message": "No location provided; ask the user for local weather or give general guidance.",
        }

    esc = client or get_external_client()
    place = _geocode_location(clean_location, client=esc)
    if place is None:
        return {
            "available": False,
            "location": clean_location,
            "message": "Weather lookup unavailable; use user-provided weather or general seasonal guidance.",
        }

    wx_res = esc.get_json(
        "open_meteo_weather",
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": place["latitude"],
            "longitude": place["longitude"],
            "current": "temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m",
        },
    )
    if not wx_res["ok"] or not isinstance(wx_res["data"], dict):
        return {
            "available": False,
            "location": clean_location,
            "message": "Weather lookup unavailable; use user-provided weather or general seasonal guidance.",
        }

    current = wx_res["data"].get("current") or {}
    return {
        "available": True,
        "location": place["resolved_name"],
        "temperature_c": current.get("temperature_2m"),
        "apparent_temperature_c": current.get("apparent_temperature"),
        "precipitation_mm": current.get("precipitation"),
        "wind_speed_kmh": current.get("wind_speed_10m"),
        "weather_code": current.get("weather_code"),
    }


def _classify_air_quality_advisory(
    *,
    us_aqi: Optional[float],
    european_aqi: Optional[float],
    pm2_5: Optional[float],
    aqi_sensitivity: str,
) -> tuple[str, str]:
    """Compute calibrated 4-tier outdoor advisory with tightened thresholds for respiratory sensitivity."""
    is_sensitive = (aqi_sensitivity or "normal").strip().lower() == "high"
    aqi_val = us_aqi if us_aqi is not None else european_aqi
    pm_val = pm2_5

    if is_sensitive:
        if (aqi_val is not None and aqi_val > 100) or (pm_val is not None and pm_val > 35.4):
            return (
                "move_indoors",
                "Air quality is unfavorable for respiratory sensitivity; move workouts indoors and follow your clinician's action plan.",
            )
        if (aqi_val is not None and aqi_val > 75) or (pm_val is not None and pm_val > 25.0):
            return (
                "limit_intense_outdoor",
                "Elevated particulate/AQI for respiratory sensitivity; keep outdoor effort light/short or train indoors, and follow your clinician's action plan.",
            )
        if (aqi_val is not None and aqi_val > 35) or (pm_val is not None and pm_val > 10.0):
            return (
                "moderate_caution",
                "Moderate air quality; warm up gradually, monitor breathing closely, and keep your prescribed reliever handy per your clinician's action plan.",
            )
        return (
            "good",
            "Air quality looks favorable, though with respiratory sensitivity you should still warm up gradually and follow your clinician's action plan.",
        )

    if (aqi_val is not None and aqi_val > 150) or (pm_val is not None and pm_val > 55.4):
        return (
            "move_indoors",
            "Air quality is unhealthy for outdoor exercise; move your session indoors.",
        )
    if (aqi_val is not None and aqi_val > 100) or (pm_val is not None and pm_val > 35.4):
        return (
            "limit_intense_outdoor",
            "Air quality is elevated; limit prolonged or high-intensity outdoor exertion or train indoors.",
        )
    if (aqi_val is not None and aqi_val > 50) or (pm_val is not None and pm_val > 12.0):
        return (
            "moderate_caution",
            "Moderate air quality; suitable for most outdoor activity while watching breathing comfort.",
        )
    return ("good", "Air quality is good for outdoor exercise.")


def fetch_air_quality_data(
    location: str,
    *,
    aqi_sensitivity: str = "normal",
    client: Optional[ExternalServiceClient] = None,
) -> dict[str, Any]:
    """Fetch current air quality & UV from Open-Meteo with explicit AQI scale labeling."""
    clean_location = (location or "").strip()
    if not clean_location:
        return {
            "available": False,
            "location": "",
            "message": "No location provided; ask the user for their city before checking air quality.",
        }

    esc = client or get_external_client()
    place = _geocode_location(clean_location, client=esc)
    if place is None:
        return {
            "available": False,
            "location": clean_location,
            "message": "Air quality lookup unavailable for this location.",
        }

    aq_res = esc.get_json(
        "open_meteo_air_quality",
        "https://air-quality-api.open-meteo.com/v1/air-quality",
        params={
            "latitude": place["latitude"],
            "longitude": place["longitude"],
            "current": "pm2_5,pm10,us_aqi,european_aqi,uv_index",
        },
    )
    if not aq_res["ok"] or not isinstance(aq_res["data"], dict):
        return {
            "available": False,
            "location": place["resolved_name"],
            "message": "Air quality lookup unavailable right now; monitor local conditions before outdoor workouts.",
        }

    current = aq_res["data"].get("current") or {}
    us_aqi = current.get("us_aqi")
    eu_aqi = current.get("european_aqi")
    pm2_5 = current.get("pm2_5")
    pm10 = current.get("pm10")
    uv_index = current.get("uv_index")

    aqi_index_used = "US AQI" if us_aqi is not None else "European AQI"
    advisory, advisory_message = _classify_air_quality_advisory(
        us_aqi=us_aqi,
        european_aqi=eu_aqi,
        pm2_5=pm2_5,
        aqi_sensitivity=aqi_sensitivity,
    )

    return {
        "available": True,
        "location": place["resolved_name"],
        "aqi_index_used": aqi_index_used,
        "aqi_scale_note": "Values use US AQI / European AQI scales (which differ from India's CPCB National AQI); raw PM2.5 (µg/m³) is also included.",
        "us_aqi": us_aqi,
        "european_aqi": eu_aqi,
        "pm2_5": pm2_5,
        "pm10": pm10,
        "uv_index": uv_index,
        "aqi_sensitivity_applied": aqi_sensitivity,
        "advisory": advisory,
        "advisory_message": advisory_message,
    }


# Compendium of Physical Activities MET dataset (gross METs)
ACTIVITY_MET_TABLE: dict[str, dict[str, Any]] = {
    "walking": {"met": 3.5, "label": "Brisk Walking (5 km/h)"},
    "walking_slow": {"met": 2.8, "label": "Casual Walking (3.5 km/h)"},
    "walking_brisk": {"met": 4.3, "label": "Fast Walking (6 km/h)"},
    "jogging": {"met": 7.0, "label": "Jogging (general)"},
    "running": {"met": 9.8, "label": "Running (9.5 km/h)"},
    "running_fast": {"met": 11.5, "label": "Fast Running (12 km/h)"},
    "sprinting": {"met": 14.5, "label": "Sprint Intervals"},
    "cycling": {"met": 7.5, "label": "Cycling (moderate, 19-22 km/h)"},
    "cycling_light": {"met": 5.5, "label": "Light Cycling (<16 km/h)"},
    "cycling_vigorous": {"met": 10.0, "label": "Vigorous Cycling (>23 km/h)"},
    "swimming": {"met": 7.0, "label": "Swimming (moderate laps)"},
    "swimming_vigorous": {"met": 9.8, "label": "Swimming (vigorous laps)"},
    "strength": {"met": 5.0, "label": "Strength / Resistance Training"},
    "weight_lifting": {"met": 5.0, "label": "Weight Lifting (moderate-vigorous)"},
    "bodyweight": {"met": 4.5, "label": "Calisthenics / Bodyweight Training"},
    "hiit": {"met": 8.5, "label": "HIIT / Circuit Training"},
    "yoga": {"met": 2.5, "label": "Hatha Yoga"},
    "power_yoga": {"met": 4.0, "label": "Vinyasa / Power Yoga"},
    "pilates": {"met": 3.0, "label": "Pilates"},
    "stretching": {"met": 2.3, "label": "Stretching / Mobility"},
    "jump_rope": {"met": 11.0, "label": "Skipping / Jump Rope"},
    "badminton": {"met": 5.5, "label": "Badminton (singles/doubles)"},
    "tennis": {"met": 7.3, "label": "Tennis"},
    "cricket": {"met": 4.8, "label": "Cricket"},
    "football": {"met": 7.0, "label": "Football / Soccer"},
    "basketball": {"met": 6.5, "label": "Basketball"},
    "hiking": {"met": 6.0, "label": "Hiking"},
    "stair_climbing": {"met": 8.0, "label": "Stair Climbing"},
    "elliptical": {"met": 5.0, "label": "Elliptical Trainer"},
    "rowing": {"met": 7.0, "label": "Rowing Machine (moderate)"},
    "dancing": {"met": 5.0, "label": "Aerobic Dancing / Zumba"},
    "boxing": {"met": 7.8, "label": "Boxing / Kickboxing Bag Work"},
}

_ACTIVITY_ALIASES: dict[str, str] = {
    "run": "running",
    "jog": "jogging",
    "walk": "walking",
    "brisk walk": "walking_brisk",
    "cycle": "cycling",
    "biking": "cycling",
    "bike": "cycling",
    "swim": "swimming",
    "gym": "strength",
    "weights": "weight_lifting",
    "weight training": "strength",
    "resistance training": "strength",
    "skipping": "jump_rope",
    "rope": "jump_rope",
    "soccer": "football",
    "zumba": "dancing",
    "cardio": "hiit",
    "mobility": "stretching",
}


def lookup_activity_met(activity_type: str) -> dict[str, Any]:
    """Return Compendium of Physical Activities gross/net METs for an activity."""
    norm = _normalize_food_text(activity_type).replace(" ", "_")
    norm_space = _normalize_food_text(activity_type)

    if norm_space in _ACTIVITY_ALIASES:
        norm = _ACTIVITY_ALIASES[norm_space]
    elif norm in ACTIVITY_MET_TABLE:
        pass
    else:
        matched_key = None
        for key in ACTIVITY_MET_TABLE:
            if key in norm or norm in key:
                matched_key = key
                break
        if matched_key is None:
            for alias, target in _ACTIVITY_ALIASES.items():
                if alias in norm_space:
                    matched_key = target
                    break
        if matched_key is not None:
            norm = matched_key

    entry = ACTIVITY_MET_TABLE.get(norm)
    if entry is None:
        return {
            "found": False,
            "activity_key": norm or "general_exercise",
            "label": activity_type.strip() or "General Exercise",
            "gross_met": 5.0,
            "net_met": 4.0,
            "is_default_met": True,
        }

    gross_met = float(entry["met"])
    return {
        "found": True,
        "activity_key": norm,
        "label": entry["label"],
        "gross_met": gross_met,
        "net_met": round(max(0.0, gross_met - 1.0), 2),
        "is_default_met": False,
    }
