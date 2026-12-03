import os
import re
import json
import random
import logging
import time
import hashlib
import hmac
import base64
import requests
from flask import Flask, request, abort
from twilio.twiml.messaging_response import MessagingResponse
from twilio.request_validator import RequestValidator
from supabase import create_client, Client
from dotenv import load_dotenv
from collections import defaultdict
from threading import Lock
from translations import t

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

app = Flask(__name__)

supabase: Client = create_client(
    os.environ["SUPABASE_URL"].rstrip("/").replace("/rest/v1", ""),
    os.environ["SUPABASE_KEY"],
)

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM = os.environ.get("TWILIO_WHATSAPP_NUMBER", "whatsapp:+14155238886")

# ── Security ───────────────────────────────────────────────────────────────────

_rate_store: dict = defaultdict(list)
_rate_lock = Lock()
RATE_LIMIT_MAX = 10
RATE_LIMIT_WINDOW = 60

def is_rate_limited(phone: str) -> bool:
    now = time.time()
    with _rate_lock:
        timestamps = _rate_store[phone]
        timestamps = [t for t in timestamps if now - t < RATE_LIMIT_WINDOW]
        _rate_store[phone] = timestamps
        if len(timestamps) >= RATE_LIMIT_MAX:
            return True
        timestamps.append(now)
        return False


def validate_twilio_signature(request) -> bool:
    strict = os.environ.get("TWILIO_STRICT_VALIDATION", "false").lower() == "true"
    if not TWILIO_AUTH_TOKEN:
        log.warning("⚠️ TWILIO_AUTH_TOKEN not set — skipping signature validation")
        return True
    try:
        validator = RequestValidator(TWILIO_AUTH_TOKEN)
        signature = request.headers.get("X-Twilio-Signature", "")
        if not signature:
            log.warning("No Twilio signature header")
            return not strict
        params = request.form.to_dict()
        urls_to_try = [
            request.url.replace("http://", "https://"),
            request.url,
            f"https://pantry-whatsapp-production.up.railway.app/whatsapp",
        ]
        for url in urls_to_try:
            if validator.validate(url, params, signature):
                log.info(f"✅ Signature valid with URL: {url}")
                return True
        log.warning(f"🚨 Signature invalid. Strict={strict}. URL tried: {urls_to_try[0]}")
        return not strict
    except Exception as e:
        log.warning(f"Signature validation error: {e}")
        return True


def sanitise_input(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return text[:1000].strip()

CUISINES = [
    "Kenyan", "Indian", "Italian", "Chinese",
    "Mexican", "Mediterranean", "American", "International"
]

# ── Tier limits ────────────────────────────────────────────────────────────────
TIER_LIMITS = {
    "free": {
        "recipe_suggestions": 5,
        "photo_scans": 2,
        "ai_chef_chats": 3,
        "pantry_items": 20,
        "saved_recipes": 20,
    },
    "premium": {
        "recipe_suggestions": 999,
        "photo_scans": 999,
        "ai_chef_chats": 999,
        "pantry_items": 999,
        "saved_recipes": 999,
    },
}

PREMIUM_PRICE = "Ksh 299/month"

# ── Abuse filter — basic keyword list (DB has more) ───────────────────────────
LOCAL_BLOCKED = [
    "fuck", "shit", "bitch", "bastard", "kill yourself",
    "i will hack", "motherfucker", "asshole", "cunt",
]

HELP_MSG = """🍳 *Tunapika* — What can I do?

*Getting recipes:*
🍽️ *cook* — Suggest a recipe
🌅 *breakfast* — Breakfast ideas
☀️ *lunch* — Lunch ideas
🌙 *dinner* — Dinner ideas
📅 *meal prep* — Weekly meal plan

*Your pantry:*
🧺 *pantry* — View ingredients
Just tell me naturally what you have or used up!
_"I just bought chicken and tomatoes"_
_"I finished the rice"_

*Recipes:*
⭐ *saved* — Your saved recipes
_"save Pilau"_ — Save a recipe

*Profile:*
👤 *profile* — View your profile
✏️ *edit profile* — Update preferences

Type *help* anytime to see this menu."""


# ── NLU: ingredient extraction ────────────────────────────────────────────────

REMOVE_SIGNALS = [
    "used up", "ran out", "no more", "finished", "don't have", "do not have",
    "out of", "used the last", "all out", "none left", "imekwisha", "nimemaliza",
    "hakuna", "nimetumia", "imeisha", "used all",
]

ADD_SIGNALS = [
    "i have", "i also have", "i've got", "i also got", "i got", "i bought",
    "i also bought", "just bought", "just got", "also picked up", "also got",
    "we have", "we also have", "at home", "in my fridge", "in the fridge",
    "in my kitchen", "i picked up", "picked up", "i found", "there's some",
    "got some", "went shopping", "from the shop", "from the market",
    "i picked", "purchased", "i also picked", "forgot to mention",
    "also have", "oh and i have", "oh i also",
    "one ", "two ", "three ", "a packet", "a bag", "a bunch", "a loaf",
    "a tin", "a can", "a bottle", "a kilo", "half a", "some ",
    "nimenunua", "niko na", "nimepata", "niko nazo", "kuna", "nimebuy",
    "pia niko na", "pia nimenunua", "niko na", "nina ", "tuna ",
    "niliambia", "nimechukua", "nimepata",
]


def parse_pantry_intent_local(message: str, known_ingredients: list[str]) -> dict:
    m = message.lower()
    is_remove = any(sig in m for sig in REMOVE_SIGNALS)
    is_add = any(sig in m for sig in ADD_SIGNALS)
    if not is_remove and not is_add:
        return {"intent": "none", "ingredients": []}
    intent = "remove" if is_remove else "add"
    found = []
    for ing in known_ingredients:
        ing_lower = ing.lower()
        if re.search(r'\b' + re.escape(ing_lower) + r'\b', m):
            found.append(ing)
    log.info(f"🔍 Local NLU: intent={intent}, found={found}")
    return {"intent": intent, "ingredients": found}


def parse_pantry_intent(message: str, known_ingredients: list[str]) -> dict:
    is_complex = len(message.split()) > 8 or "," in message
    if ANTHROPIC_API_KEY and is_complex:
        known_str = ", ".join(known_ingredients[:150])
        prompt = f"""You are a smart pantry assistant for a Kenyan cooking app. A user sent this WhatsApp message listing their ingredients:

"{message}"

Your job: extract ALL food ingredients from this message and match them to our database.

Known ingredients database: {known_str}

Rules:
1. This is clearly an ADD message (user is listing what they have)
2. Extract every food item mentioned, including spices, condiments, dairy, grains, proteins, vegetables
3. Match to the closest name in our database (handle variants, quantities, descriptions)
4. Only include items that exist in our database (exact or close match)
5. Ignore quantities (kg, packets, crates etc)

Respond ONLY with valid JSON:
{{"intent": "add", "ingredients": ["ingredient1", "ingredient2", ...]}}"""

        try:
            resp = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-haiku-4-5-20251001",
                    "max_tokens": 400,
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=10,
            )
            text = resp.json()["content"][0]["text"].strip()
            text = re.sub(r"```json|```", "", text).strip()
            result = json.loads(text)
            log.info(f"🤖 Claude NLU: found {len(result.get('ingredients', []))} ingredients")
            return result
        except Exception as e:
            log.warning(f"Claude NLU failed: {e}")

    return parse_pantry_intent_local(message, known_ingredients)


# ── DB helpers ─────────────────────────────────────────────────────────────────

def get_or_create_user(whatsapp_number: str, display_name: str = "") -> dict | None:
    number = whatsapp_number.replace("whatsapp:", "").strip()
    res = supabase.table("users").select("*").eq("whatsapp_number", number).execute()
    if res.data:
        return res.data[0]
    insert = supabase.table("users").insert({
        "whatsapp_number": number,
        "full_name": display_name or "Friend",
        "timezone": "Africa/Nairobi",
        "onboarding_complete": False,
        "onboarding_step": 0,
    }).execute()
    return insert.data[0] if insert.data else None


def update_user(user_id: str, data: dict):
    supabase.table("users").update(data).eq("id", user_id).execute()


def get_all_ingredient_names() -> list[str]:
    res = supabase.table("ingredients").select("name").execute()
    return [r["name"] for r in res.data]


def get_user_pantry(user_id: str) -> list[dict]:
    res = (
        supabase.table("user_pantry_items")
        .select("id, ingredients(id, name)")
        .eq("user_id", user_id)
        .execute()
    )
    return [
        {"pantry_item_id": r["id"], "id": r["ingredients"]["id"], "name": r["ingredients"]["name"]}
        for r in res.data
        if r.get("ingredients") and r["ingredients"].get("name")
    ]


def get_pantry_names(user_id: str) -> list[str]:
    return [i["name"].lower() for i in get_user_pantry(user_id)]


# ── Household / Shared Pantry ──────────────────────────────────────────────────

def get_household_members(household_id: str) -> list[dict]:
    """Return all users in a household."""
    try:
        res = supabase.table("users").select("id, full_name, whatsapp_number").eq("household_id", household_id).execute()
        return res.data or []
    except Exception as e:
        log.warning(f"get_household_members failed: {e}")
        return []


def get_household_pantry_names(user: dict) -> list[str]:
    """Return merged pantry for user + all household members."""
    household_id = user.get("household_id")
    if not household_id:
        return get_pantry_names(user["id"])
    members = get_household_members(household_id)
    all_names: set[str] = set()
    for m in members:
        all_names.update(get_pantry_names(m["id"]))
    return list(all_names)


def create_household(user_id: str, name: str = None) -> dict | None:
    """Create a new household, set the creator as a member."""
    try:
        res = supabase.table("households").insert({
            "created_by": user_id,
            "name": name,
        }).execute()
        if not res.data:
            return None
        household = res.data[0]
        supabase.table("users").update({"household_id": household["id"]}).eq("id", user_id).execute()
        return household
    except Exception as e:
        log.warning(f"create_household failed: {e}")
        return None


def join_household_by_code(user_id: str, code: str) -> dict | None:
    """Join an existing household via invite code."""
    try:
        res = supabase.table("households").select("*").eq("invite_code", code.upper().strip()).execute()
        if not res.data:
            return None
        household = res.data[0]
        supabase.table("users").update({"household_id": household["id"]}).eq("id", user_id).execute()
        return household
    except Exception as e:
        log.warning(f"join_household_by_code failed: {e}")
        return None


def leave_household(user_id: str):
    """Remove user from their household."""
    try:
        supabase.table("users").update({"household_id": None}).eq("id", user_id).execute()
    except Exception as e:
        log.warning(f"leave_household failed: {e}")


def handle_household(msg: str, user: dict) -> str:
    """Handle all household/shared pantry commands."""
    m = msg.strip().lower()
    user_id = user["id"]
    lang = user.get("language", "en")
    name = user.get("full_name", "Friend")
    sw = lang == "sw"
    household_id = user.get("household_id")

    # Show household status / menu
    if m in ("household", "shared pantry", "family pantry", "familia", "nyumba"):
        if household_id:
            members = get_household_members(household_id)
            member_names = [m2.get("full_name") or "Member" for m2 in members]
            try:
                hh = supabase.table("households").select("invite_code, name").eq("id", household_id).execute()
                invite_code = hh.data[0]["invite_code"] if hh.data else "??????"
                hh_name = hh.data[0].get("name") or "Your Household"
            except Exception:
                invite_code = "??????"
                hh_name = "Your Household"
            if sw:
                return (
                    f"👨‍👩‍👧 *{hh_name}*\n\n"
                    f"Wanachama ({len(members)}): {', '.join(member_names)}\n"
                    f"Nambari ya mwaliko: *{invite_code}*\n\n"
                    "_Shiriki nambari hii na familia yako ili wajiunganishe!_\n\n"
                    "• Andika *leave household* kutoka kwenye kikundi"
                )
            return (
                f"👨‍👩‍👧 *{hh_name}*\n\n"
                f"Members ({len(members)}): {', '.join(member_names)}\n"
                f"Invite code: *{invite_code}*\n\n"
                "_Share this code with family to join your shared pantry!_\n\n"
                "• Type *leave household* to leave the group"
            )
        else:
            if sw:
                return (
                    f"👨‍👩‍👧 *Pantry ya Pamoja*\n\n"
                    "Shiriki pantry na familia yako — mtu yeyote anayeongeza viungo, "
                    "kila mtu ataona!\n\n"
                    "• Andika *create household* kuunda kikundi kipya\n"
                    "• Andika *join XXXXXX* kujiunga na kikundi (tumia nambari ya mwaliko)"
                )
            return (
                f"👨‍👩‍👧 *Shared Pantry*\n\n"
                "Share your pantry with family — anyone who adds ingredients, "
                "everyone can cook with them!\n\n"
                "• Type *create household* to start a new group\n"
                "• Type *join XXXXXX* to join one (use the invite code)"
            )

    # Create household
    if m in ("create household", "create family", "unda kikundi"):
        if household_id:
            if sw:
                return "⚠️ Tayari uko kwenye kikundi! Andika *household* kuona maelezo."
            return "⚠️ You're already in a household! Type *household* to see details."
        hh = create_household(user_id, name=f"{name}'s Kitchen")
        if not hh:
            return "😕 Something went wrong. Please try again."
        code = hh["invite_code"]
        if sw:
            return (
                f"✅ Kikundi chako kimoundwa!\n\n"
                f"Nambari ya mwaliko: *{code}*\n\n"
                f"Mwambie mtu wa familia yako:\n"
                f"_Andika 'join {code}' kwenye Tunapika_\n\n"
                "Pantry yenu itashirikiwa mara moja! 🎉"
            )
        return (
            f"✅ Your household is created!\n\n"
            f"Invite code: *{code}*\n\n"
            f"Tell your family member:\n"
            f"_Type 'join {code}' on Tunapika_\n\n"
            "Your pantry will be shared instantly! 🎉"
        )

    # Join household
    if m.startswith("join "):
        code = msg.strip()[5:].strip()
        if not code:
            return "Type the invite code after join, e.g. _join ABC123_"
        if household_id:
            if sw:
                return "⚠️ Tayari uko kwenye kikundi! Toka kwanza kwa *leave household*."
            return "⚠️ You're already in a household! Type *leave household* first."
        hh = join_household_by_code(user_id, code)
        if not hh:
            if sw:
                return f"❌ Nambari '{code}' haikupatikana. Angalia tena na ujaribu."
            return f"❌ Code '{code}' not found. Double-check and try again."
        members = get_household_members(hh["id"])
        member_names = [m2.get("full_name") or "Member" for m2 in members if m2["id"] != user_id]
        if sw:
            return (
                f"✅ Umejiunga na kikundi cha *{hh.get('name', 'familia')}*!\n\n"
                f"Wanachama: {', '.join(member_names) or 'wewe peke yako kwa sasa'}\n\n"
                "Pantry yenu sasa inashirikiwa. Andika *cook* kupata mapendekezo! 🎉"
            )
        return (
            f"✅ You've joined *{hh.get('name', 'the household')}*!\n\n"
            f"Members: {', '.join(member_names) or 'just you so far'}\n\n"
            "Your pantries are now shared. Type *cook* for recipe suggestions! 🎉"
        )

    # Leave household
    if m in ("leave household", "leave family", "toka kikundi"):
        if not household_id:
            if sw:
                return "Huko kwenye kikundi chochote bado."
            return "You're not in a household yet."
        leave_household(user_id)
        if sw:
            return "✅ Umetoka kwenye kikundi. Pantry yako sasa ni yako peke yako."
        return "✅ You've left the household. Your pantry is now individual again."

    return ""


def find_ingredient_by_name(name: str) -> dict | None:
    res = supabase.table("ingredients").select("id, name").ilike("name", name.strip()).execute()
    if res.data:
        return res.data[0]
    try:
        alias_res = supabase.table("ingredient_aliases").select("ingredient_id, ingredients(id, name)").ilike("alias", name.strip()).execute()
        if alias_res.data:
            return alias_res.data[0]["ingredients"]
    except Exception:
        pass
    return None


# ── Expiry defaults (days from purchase) ──────────────────────────────────────
EXPIRY_MODIFIER_DAYS = {
    "long life": 90, "uht": 90, "ultra heat": 90,
    "fresh": 3, "raw": 2, "frozen": 90, "freeze": 90,
    "dried": 365, "dry": 365, "canned": 365, "tinned": 365,
    "tin": 365, "can": 365, "smoked": 14,
    "cooked": 3, "leftover": 2, "ripe": 2, "unripe": 7,
}

EXPIRY_DEFAULTS_DAYS: dict[str, int] = {
    "milk": 3, "maziwa": 3, "eggs": 21, "egg": 21, "mayai": 21,
    "butter": 30, "siagi": 30, "ghee": 90, "cheese": 14,
    "yoghurt": 7, "yogurt": 7, "cream": 5,
    "chicken": 2, "kuku": 2, "beef": 2, "nyama": 2,
    "mince": 2, "minced beef": 2, "pork": 2, "lamb": 2,
    "fish": 1, "samaki": 1, "tilapia": 1, "prawns": 1,
    "liver": 2, "ini": 2, "sausage": 5, "sausages": 5, "bacon": 7,
    "tomatoes": 5, "tomato": 5, "nyanya": 5,
    "onions": 30, "onion": 30, "vitunguu": 30,
    "garlic": 30, "ginger": 21, "spinach": 3, "mchicha": 3,
    "kale": 3, "sukuma wiki": 3, "cabbage": 7, "kabichi": 7,
    "carrots": 14, "carrot": 14, "karoti": 14,
    "potatoes": 21, "potato": 21, "viazi": 21,
    "sweet potatoes": 14, "avocado": 4, "parachichi": 4,
    "mango": 5, "embe": 5, "banana": 5, "ndizi": 5,
    "lemon": 14, "ndimu": 14, "lime": 14,
    "pepper": 7, "pilipili": 7, "courgette": 7, "aubergine": 7,
    "mushrooms": 5, "mushroom": 5, "pumpkin": 30, "boga": 30,
    "bread": 4, "mkate": 4, "rice": 180, "mchele": 180,
    "maize flour": 90, "unga wa mahindi": 90, "flour": 90, "unga": 90,
    "pasta": 365, "noodles": 365, "oats": 180, "chapati": 2,
    "beans": 365, "maharagwe": 365, "lentils": 365, "dengu": 365,
    "chickpeas": 365, "green grams": 365, "ndengu": 365, "peas": 365,
    "cooking oil": 180, "oil": 180, "mafuta": 180,
    "salt": 730, "chumvi": 730, "sugar": 730, "sukari": 730,
    "tomato paste": 180, "coconut milk": 365,
    "honey": 730, "asali": 730, "stock": 365,
}

def guess_expiry_days(name: str) -> int | None:
    lower = name.lower().strip()
    for mod, days in EXPIRY_MODIFIER_DAYS.items():
        if mod in lower:
            return days
    if lower in EXPIRY_DEFAULTS_DAYS:
        return EXPIRY_DEFAULTS_DAYS[lower]
    for key, days in EXPIRY_DEFAULTS_DAYS.items():
        if key in lower or lower in key:
            return days
    return None

def expiry_label(expires_at) -> str:
    if not expires_at:
        return ""
    from datetime import datetime, timezone
    if isinstance(expires_at, str):
        try:
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except Exception:
            return ""
    now = datetime.now(timezone.utc)
    days = (expires_at.date() - now.date()).days
    if days < 0:
        return "⚠️ expired"
    if days == 0:
        return "⚠️ expires today"
    if days == 1:
        return "⚠️ expires tomorrow"
    if days <= 3:
        return f"⚠️ expires in {days} days"
    return f"expires ~{expires_at.strftime('%d %b')}"


def add_ingredients(user_id: str, names: list[str]) -> tuple[list[str], list[str]]:
    added, not_found = [], []
    existing = get_pantry_names(user_id)
    # Fetch user appliances once for freezer-aware expiry
    user_row = get_user(user_id) or {}
    has_freezer = "freezer" in (user_row.get("appliances") or [])
    # Ingredients that get frozen expiry (90 days) if user has a freezer
    FREEZER_ITEMS = {
        "chicken", "beef", "lamb", "pork", "fish", "prawns", "shrimp",
        "mince", "minced", "meat", "liver", "kidney", "sausage",
    }
    for name in names:
        name = name.strip().lower()
        if not name:
            continue
        if name in existing:
            added.append(f"{name} (already in pantry)")
            continue
        ing = find_ingredient_by_name(name)
        if not ing:
            not_found.append(name)
            continue
        # Auto-set expiry from defaults
        days = guess_expiry_days(name)
        # If user has a freezer and this is a raw/freezable protein, extend to 90 days
        if has_freezer and days is not None and days <= 3:
            if any(fi in name for fi in FREEZER_ITEMS):
                days = 90
        expires_at = None
        if days:
            from datetime import datetime, timedelta, timezone
            expires_at = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        row: dict = {"user_id": user_id, "ingredient_id": ing["id"]}
        if expires_at:
            row["expires_at"] = expires_at
        supabase.table("user_pantry_items").insert(row).execute()
        added.append(ing["name"])
    return added, not_found


def remove_ingredients(user_id: str, names: list[str]) -> tuple[list[str], list[str]]:
    removed, not_found = [], []
    pantry = get_user_pantry(user_id)
    pantry_map = {i["name"].lower(): i["pantry_item_id"] for i in pantry}
    for name in names:
        name = name.strip().lower()
        if name not in pantry_map:
            not_found.append(name)
            continue
        supabase.table("user_pantry_items").delete().eq("id", pantry_map[name]).execute()
        removed.append(name)
    return removed, not_found


def format_pantry_update(action: str, items: list[str], not_found: list[str], name: str, show_menu: bool = False, lang: str = "en") -> str:
    lines = []
    if action == "add":
        real_adds = [i for i in items if "(already" not in i]
        already = [i for i in items if "(already" in i]
        if real_adds:
            lines.append(t("pantry_added_header", lang, count=len(real_adds)))
            lines += [f"  • {i}" for i in real_adds]
        if already:
            lines.append(t("pantry_already_header", lang))
            lines += [f"  • {i.replace(' (already in pantry)', '')}" for i in already]
    else:
        if items:
            lines.append(t("pantry_removed_header", lang))
            lines += [f"  • {i}" for i in items]

    if not_found:
        lines.append(t("pantry_not_found", lang))
        lines += [f"  • {i}" for i in not_found]
        lines.append(t("pantry_not_found_hint", lang))

    if not lines:
        return t("pantry_not_found_empty", lang, name=name)

    if show_menu:
        lines += ["", t("pantry_ready_with_menu", lang, name=name)]
        lines += ["", main_menu(name, lang)]
    else:
        lines += ["", t("pantry_ready_footer", lang)]
    return "\n".join(lines)


def find_matching_recipes(pantry_names: list[str], user: dict, meal_type: str = None, max_missing: int = 0) -> list[dict]:
    query = supabase.table("recipes").select(
        "id, name, description, instructions, cuisine, meal_type, "
        "prep_time_minutes, cook_time_minutes, servings, difficulty, "
        "calories_per_serving, protein_g, carbs_g, fat_g, is_ai_generated, "
        "avg_rating, rating_count, required_appliances, "
        "recipe_ingredients(ingredients(name))"
    )
    if meal_type:
        if meal_type in ("lunch", "dinner"):
            query = query.in_("meal_type", [meal_type, "quick meal"])
        else:
            query = query.eq("meal_type", meal_type)
    res = query.execute()

    allergies = [a.lower() for a in (user.get("allergies") or [])]
    disliked = [d.lower() for d in (user.get("disliked_meals") or [])]
    preferred_cuisines = [c.lower() for c in (user.get("preferred_cuisines") or [])]
    open_to_cuisines = user.get("open_to_cuisines", True)
    user_appliances = set(user.get("appliances") or [])

    matches = []
    for recipe in res.data:
        # --- Appliance filter: skip recipes that need equipment the user doesn't have ---
        required_appliances = recipe.get("required_appliances") or []
        if required_appliances and not set(required_appliances).issubset(user_appliances):
            continue

        required = []
        for ri in recipe.get("recipe_ingredients", []):
            ing = ri.get("ingredients")
            if ing and ing.get("name"):
                required.append(ing["name"].lower())
        if not required:
            continue
        if any(a in required for a in allergies):
            continue
        if any(d in recipe["name"].lower() for d in disliked):
            continue
        recipe_cuisine = (recipe.get("cuisine") or "").lower()
        if preferred_cuisines and not open_to_cuisines:
            if recipe_cuisine not in preferred_cuisines and recipe_cuisine != "kenyan":
                continue
        missing = [i for i in required if i not in pantry_names]
        if len(missing) <= max_missing:
            recipe["missing"] = missing
            recipe["match_score"] = len(required) - len(missing)
            matches.append(recipe)

    matches.sort(key=lambda r: (len(r["missing"]), -r["match_score"]))
    return matches


def find_near_matches(pantry_names: list[str], user: dict, meal_type: str = None) -> list[dict]:
    all_matches = find_matching_recipes(pantry_names, user, meal_type, max_missing=2)
    return [r for r in all_matches if len(r.get("missing", [])) > 0]


# ── Cook History & Favourites ──────────────────────────────────────────────────

INGREDIENT_CATEGORIES = {
    "tomato": "🥦 Produce", "tomatoes": "🥦 Produce", "onion": "🥦 Produce",
    "onions": "🥦 Produce", "garlic": "🥦 Produce", "ginger": "🥦 Produce",
    "carrot": "🥦 Produce", "carrots": "🥦 Produce", "potato": "🥦 Produce",
    "potatoes": "🥦 Produce", "spinach": "🥦 Produce", "kale": "🥦 Produce",
    "sukuma wiki": "🥦 Produce", "cabbage": "🥦 Produce", "pepper": "🥦 Produce",
    "peppers": "🥦 Produce", "chilli": "🥦 Produce", "lemon": "🥦 Produce",
    "lime": "🥦 Produce", "banana": "🥦 Produce", "mango": "🥦 Produce",
    "avocado": "🥦 Produce", "pumpkin": "🥦 Produce", "courgette": "🥦 Produce",
    "aubergine": "🥦 Produce", "mushroom": "🥦 Produce", "mushrooms": "🥦 Produce",
    "chicken": "🥩 Meat & Fish", "beef": "🥩 Meat & Fish", "pork": "🥩 Meat & Fish",
    "lamb": "🥩 Meat & Fish", "fish": "🥩 Meat & Fish", "tilapia": "🥩 Meat & Fish",
    "salmon": "🥩 Meat & Fish", "tuna": "🥩 Meat & Fish", "prawns": "🥩 Meat & Fish",
    "shrimp": "🥩 Meat & Fish", "mince": "🥩 Meat & Fish", "sausage": "🥩 Meat & Fish",
    "sausages": "🥩 Meat & Fish", "bacon": "🥩 Meat & Fish", "liver": "🥩 Meat & Fish",
    "milk": "🥛 Dairy & Eggs", "eggs": "🥛 Dairy & Eggs", "egg": "🥛 Dairy & Eggs",
    "butter": "🥛 Dairy & Eggs", "cheese": "🥛 Dairy & Eggs", "yoghurt": "🥛 Dairy & Eggs",
    "yogurt": "🥛 Dairy & Eggs", "cream": "🥛 Dairy & Eggs", "ghee": "🥛 Dairy & Eggs",
    "rice": "🌾 Grains & Staples", "ugali": "🌾 Grains & Staples",
    "maize flour": "🌾 Grains & Staples", "flour": "🌾 Grains & Staples",
    "bread": "🌾 Grains & Staples", "pasta": "🌾 Grains & Staples",
    "noodles": "🌾 Grains & Staples", "oats": "🌾 Grains & Staples",
    "chapati": "🌾 Grains & Staples", "semolina": "🌾 Grains & Staples",
    "quinoa": "🌾 Grains & Staples",
    "beans": "🫘 Legumes", "lentils": "🫘 Legumes", "chickpeas": "🫘 Legumes",
    "peas": "🫘 Legumes", "green grams": "🫘 Legumes", "ndengu": "🫘 Legumes",
    "kidney beans": "🫘 Legumes", "black beans": "🫘 Legumes",
    "oil": "🫙 Pantry", "cooking oil": "🫙 Pantry", "salt": "🫙 Pantry",
    "sugar": "🫙 Pantry", "cumin": "🫙 Pantry", "coriander": "🫙 Pantry",
    "turmeric": "🫙 Pantry", "paprika": "🫙 Pantry", "cinnamon": "🫙 Pantry",
    "cardamom": "🫙 Pantry", "stock": "🫙 Pantry", "tomato paste": "🫙 Pantry",
    "soy sauce": "🫙 Pantry", "vinegar": "🫙 Pantry", "honey": "🫙 Pantry",
    "coconut milk": "🫙 Pantry",
}

def categorise_ingredient(name: str) -> str:
    lower = name.lower().strip()
    for key, cat in INGREDIENT_CATEGORIES.items():
        if key in lower or lower in key:
            return cat
    return "🛍️ Other"


def get_saved_recipes(user_id: str) -> list[dict]:
    try:
        res = (
            supabase.table("saved_recipes")
            .select("id, title, meal_type, cuisine, is_favourite, cooked_at")
            .eq("user_id", user_id)
            .order("cooked_at", desc=True)
            .execute()
        )
        return res.data or []
    except Exception as e:
        log.warning(f"get_saved_recipes failed: {e}")
        return []


def save_recipe_for_user(user_id: str, title: str, recipe_text: str,
                          meal_type: str = None, cuisine: str = None,
                          user: dict = None) -> str:
    lang = (user or {}).get("language", "en")
    name = (user or {}).get("full_name", "Friend")
    allowed, limit_msg = check_limit(user or {"id": user_id}, "saved_recipes")
    if not allowed:
        return limit_msg
    try:
        existing = (supabase.table("saved_recipes")
                    .select("id").eq("user_id", user_id)
                    .ilike("title", title.strip()).execute())
        if existing.data:
            return (f"⭐ *{title}* is already in your saved recipes!"
                    if lang == "en" else
                    f"⭐ *{title}* tayari ipo kwenye mapishi yako!")
        supabase.table("saved_recipes").insert({
            "user_id": user_id, "title": title.strip(),
            "recipe_text": recipe_text, "meal_type": meal_type, "cuisine": cuisine,
        }).execute()
    except Exception as e:
        log.warning(f"save_recipe_for_user failed: {e}")
        return ("❌ Could not save recipe. Try again." if lang == "en"
                else "❌ Haikuweza kuhifadhi. Jaribu tena.")
    if lang == "sw":
        return (f"💾 *{title}* imehifadhiwa, {name}!\n\n"
                "Pata wakati wowote kwa kuandika *mapishi yangu*.\n\n"
                "🍳 *cook* — pata mapishi mengine\n"
                "🛒 *orodha ya manunuzi* — panga manunuzi")
    return (f"💾 *{title}* saved to your recipes, {name}!\n\n"
            "Find it anytime by typing *my recipes*.\n\n"
            "🍳 *cook* — get another recipe\n"
            "🛒 *shopping list* — plan your shopping")


def format_saved_recipes_list(recipes: list[dict], lang: str = "en") -> str:
    if not recipes:
        return ("⭐ No saved recipes yet.\n\nAfter getting a recipe, reply *save* to keep it."
                if lang == "en" else
                "⭐ Hamna mapishi yaliyohifadhiwa.\n\nBaada ya kupata mapishi, andika *hifadhi*.")
    lines = ["📖 *Your Saved Recipes*\n" if lang == "en" else "📖 *Mapishi Yako*\n"]
    for i, r in enumerate(recipes[:20], 1):
        star = "⭐ " if r.get("is_favourite") else ""
        meal = f" ({r['meal_type']})" if r.get("meal_type") else ""
        lines.append(f"{i}. {star}{r['title']}{meal}")
    lines += ["", ("Type *recipe 3* to see recipe #3, or *cook* for new suggestions."
                   if lang == "en" else
                   "Andika *mapishi 3* kuona mapishi #3, au *cook* kwa mapendekezo mapya.")]
    return "\n".join(lines)


def get_saved_recipe_by_number(user_id: str, number: int) -> dict | None:
    try:
        res = (supabase.table("saved_recipes").select("*")
               .eq("user_id", user_id).order("cooked_at", desc=True).execute())
        recipes = res.data or []
        if 1 <= number <= len(recipes):
            return recipes[number - 1]
    except Exception as e:
        log.warning(f"get_saved_recipe_by_number failed: {e}")
    return None


# ── Budget-Aware Cooking ───────────────────────────────────────────────────────

def get_user_prices(user_id: str) -> dict:
    """Return {ingredient_name_lower: {price, unit}} for a user."""
    try:
        res = (supabase.table("ingredient_prices")
               .select("ingredient_name, price_ksh, unit")
               .eq("user_id", user_id).execute())
        return {r["ingredient_name"].lower(): {"price": float(r["price_ksh"]), "unit": r.get("unit", "unit")}
                for r in (res.data or [])}
    except Exception as e:
        log.warning(f"get_user_prices failed: {e}")
        return {}


def set_user_price(user_id: str, ingredient: str, price: float, unit: str = "unit") -> str:
    try:
        supabase.table("ingredient_prices").upsert({
            "user_id": user_id,
            "ingredient_name": ingredient.lower().strip(),
            "price_ksh": price,
            "unit": unit,
            "updated_at": "now()",
        }, on_conflict="user_id,ingredient_name").execute()
        return f"✅ Saved: *{ingredient}* = Ksh {price:.0f} per {unit}"
    except Exception as e:
        log.warning(f"set_user_price failed: {e}")
        return "❌ Could not save price. Try again."


def remove_user_price(user_id: str, ingredient: str) -> str:
    try:
        supabase.table("ingredient_prices").delete().eq("user_id", user_id).eq(
            "ingredient_name", ingredient.lower().strip()).execute()
        return f"✅ Removed price for *{ingredient}*."
    except Exception as e:
        log.warning(f"remove_user_price failed: {e}")
        return "❌ Could not remove price. Try again."


def format_my_prices(user_id: str, lang: str = "en") -> str:
    prices = get_user_prices(user_id)
    if not prices:
        tip = ("No prices set yet.\n\nSet them with:\n"
               "*price chicken 350* — Ksh 350 per unit\n"
               "*price rice 120 kg* — Ksh 120/kg"
               if lang == "en" else
               "Hamna bei zilizowekwa.\n\nWeka kwa:\n"
               "*bei kuku 350* — Ksh 350 kwa kila kipande")
        return f"💰 *My Ingredient Prices*\n\n{tip}"
    header = "💰 *My Ingredient Prices*\n" if lang == "en" else "💰 *Bei Zangu*\n"
    lines = [header]
    for n, info in sorted(prices.items()):
        lines.append(f"  • {n.title()} — Ksh {info['price']:.0f}/{info['unit']}")
    lines += ["", ("Update: *price chicken 400* | Remove: *remove price chicken*"
                   if lang == "en" else
                   "Badilisha: *bei kuku 400* | Ondoa: *ondoa bei kuku*")]
    return "\n".join(lines)


def budget_cook_prompt(budget: float, pantry_names: list[str], user: dict) -> str:
    """Ask Claude to suggest a recipe within the given budget."""
    user_id = user["id"]
    lang = user.get("language", "en")
    prices = get_user_prices(user_id)

    if prices:
        price_lines = "\n".join(
            f"- {n.title()}: Ksh {v['price']:.0f} per {v['unit']}" for n, v in prices.items())
        price_context = (
            f"The user has set these ingredient prices (Kenyan market):\n{price_lines}\n"
            "Use these prices to estimate cost. For missing ingredients, estimate based on "
            "typical Nairobi market prices.")
    else:
        price_context = (
            "The user hasn't set custom prices. Estimate using typical Nairobi market prices "
            "(chicken breast ~Ksh 350/kg, rice ~Ksh 120/kg, tomatoes ~Ksh 50/kg, "
            "onions ~Ksh 60/kg, cooking oil ~Ksh 200/litre, eggs ~Ksh 15 each).")

    pantry_str = ", ".join(pantry_names) if pantry_names else "nothing specific"
    lang_instruction = "Reply in Swahili." if lang == "sw" else "Reply in English."

    # Build cooking equipment context
    cooking_method = user.get("cooking_method") or "gas"
    appliances = user.get("appliances") or []
    method_labels = {
        "gas": "a gas cooker", "electric": "an electric cooker/hotplate",
        "jiko": "a charcoal jiko", "mixed": "a gas cooker and charcoal jiko",
    }
    method_desc = method_labels.get(cooking_method, "a gas cooker")
    if appliances:
        appliance_labels = {
            "freezer": "freezer", "oven": "oven", "blender": "blender",
            "microwave": "microwave", "air_fryer": "air fryer",
            "pressure_cooker": "pressure cooker", "outdoor_jiko": "outdoor charcoal jiko",
        }
        appliance_list = ", ".join(appliance_labels.get(a, a) for a in appliances)
        equip_context = f"Cooks on {method_desc}, also has: {appliance_list}."
    else:
        equip_context = f"Cooks on {method_desc} only, no special appliances."

    prompt = f"""You are a helpful Kenyan cooking assistant. The user wants to cook a meal within Ksh {budget:.0f}.

Their pantry: {pantry_str}

{price_context}

Cooking equipment: {equip_context}
Only suggest techniques their equipment supports (no oven baking without an oven, etc.).

Suggest ONE practical, delicious recipe that fits within Ksh {budget:.0f} for a family of 4, uses Kenyan market ingredients, and prioritises what they already have.

Format:
🍽️ **[Recipe Name]**
_[Brief description]_

**Ingredients** (estimated cost):
- [Ingredient]: [qty] — Ksh [cost]
**Total estimated cost: Ksh [X]**

**Instructions:**
1. [Step]
...

💡 **Budget tip:** [One money-saving tip]

{lang_instruction}"""

    try:
        import anthropic as _anthropic
        client = _anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        resp = client.messages.create(
            model="claude-opus-4-5",
            max_tokens=1200,
            messages=[{"role": "user", "content": prompt}],
        )
        recipe_text = resp.content[0].text.strip()
        # Derive a title from the first line (e.g. "🍽️ **Rice and Beans**")
        first_line = recipe_text.splitlines()[0] if recipe_text else ""
        title_clean = re.sub(r"[🍽️*_]", "", first_line).strip() or f"Budget Recipe (Ksh {budget:.0f})"
        # Store for *save* trigger
        update_user(user_id, {
            "last_recipe_title": title_clean,
            "last_recipe_text": recipe_text,
            "last_recipe_meal_type": None,
            "last_recipe_cuisine": "Kenyan",
        })
        # Inject deep fry tip if applicable
        fry_tip = ""
        if re.search(r"deep.?fry|fry in.{0,15}oil|heat oil.{0,30}fry|fry until.{0,30}golden", recipe_text.lower()):
            fry_tip = (
                "\n\n💡 *No thermometer? Test your oil:* Dip the handle of a wooden spoon in — "
                "steady bubbles around it means it's ready. 🥢"
                if lang == "en" else
                "\n\n💡 *Jua mafuta yako yako tayari:* Tia upande wa kijiti cha mti ndani — "
                "mapovu yanazunguka inamaanisha mafuta yako tayari. 🥢"
            )
        save_prompt = ("\n\n💾 Reply *save* to keep this recipe, or *cook* for more ideas."
                       if lang == "en" else
                       "\n\n💾 Andika *hifadhi* kuweka mapishi haya, au *cook* kwa zaidi.")
        return recipe_text + fry_tip + save_prompt
    except Exception as e:
        log.error(f"budget_cook_prompt failed: {e}")
        return ("❌ Could not generate a budget recipe right now. Try again shortly."
                if lang == "en" else "❌ Haikuweza kupata mapishi. Jaribu tena.")


def log_message(user_id: str, direction: str, body: str):
    try:
        supabase.table("message_logs").insert({
            "user_id": user_id, "direction": direction, "message_text": body, "intent": "",
        }).execute()
    except Exception as e:
        log.warning(f"Could not log: {e}")


def format_recipe(recipe: dict, show_nutrition: bool = True, lang: str = "en") -> str:
    ingredients = [
        ri["ingredients"]["name"]
        for ri in recipe.get("recipe_ingredients", [])
        if ri.get("ingredients") and ri["ingredients"].get("name")
    ]
    cuisine = recipe.get("cuisine", "")
    meal_type = recipe.get("meal_type", "")
    is_ai = recipe.get("is_ai_generated", False)
    display_name = (recipe.get("name_sw") or recipe.get("name", "")) if lang == "sw" else recipe.get("name", "")
    display_desc = (recipe.get("description_sw") or recipe.get("description", "")) if lang == "sw" else recipe.get("description", "")

    tag_parts = []
    if cuisine:
        tag_parts.append(cuisine)
    if meal_type:
        tag_parts.append(meal_type)
    if is_ai:
        tag_parts.append("✨ AI recipe")
    tag = f"_{' • '.join(tag_parts)}_" if tag_parts else ""

    lines = [f"🍽️ *{display_name}*"]
    if tag:
        lines.append(tag)

    timing = []
    if recipe.get("prep_time_minutes"):
        timing.append(f"Prep: {recipe['prep_time_minutes']}min")
    if recipe.get("cook_time_minutes"):
        timing.append(f"Cook: {recipe['cook_time_minutes']}min")
    if recipe.get("servings"):
        timing.append(f"Serves: {recipe['servings']}")
    if recipe.get("difficulty"):
        timing.append(f"{recipe['difficulty'].title()}")
    if timing:
        lines.append(f"⏱ _{' | '.join(timing)}_")

    lines.append("")
    if display_desc:
        lines += [display_desc, ""]

    if ingredients:
        lines.append("🛒 *Ingredients:*")
        lines += [f"  • {i}" for i in ingredients]
        lines.append("")

    steps = recipe.get("instructions") or ""
    if steps:
        lines.append("👨‍🍳 *Steps:*")
        step_list = steps if isinstance(steps, list) else str(steps).split("\n")
        for n, s in enumerate(step_list, 1):
            s = str(s).strip()
            if not s:
                continue
            s = re.sub(r'^Step\s*\d+[\.\:]\s*', '', s, flags=re.IGNORECASE)
            s = re.sub(r'^\d+[\.\:]\s*', '', s)
            if s:
                lines.append(f"  {n}. {s}")
        lines.append("")

    # Practical cooking tips based on method
    instructions_lower = (recipe.get("instructions") or "").lower()
    if re.search(r"deep.?fry|deep fry|fry in.{0,15}oil|fry until.{0,30}golden|heat oil.{0,30}fry", instructions_lower):
        if lang == "sw":
            lines.append(
                "💡 *Jinsi ya kujua mafuta yako yako tayari (bila thermometer):*\n"
                "  Chukua upande wa kijiti cha mti na tia ndani ya mafuta — kama mapovu "
                "yanaanza kuzunguka kijiti, mafuta yako tayari kupika. 🥢"
            )
        else:
            lines.append(
                "💡 *No thermometer? Here's how to test your oil is ready:*\n"
                "  Dip the handle end of a wooden spoon into the oil — if bubbles form "
                "steadily around it, the oil is hot enough to fry. 🥢"
            )
        lines.append("")

    if show_nutrition and recipe.get("calories_per_serving"):
        lines.append("📊 *Nutrition (per serving):*")
        nutrition = []
        if recipe.get("calories_per_serving"):
            nutrition.append(f"🔥 {recipe['calories_per_serving']} cal")
        if recipe.get("protein_g"):
            nutrition.append(f"💪 {recipe['protein_g']}g protein")
        if recipe.get("carbs_g"):
            nutrition.append(f"🌾 {recipe['carbs_g']}g carbs")
        if recipe.get("fat_g"):
            nutrition.append(f"🥑 {recipe['fat_g']}g fat")
        lines.append("  " + "  |  ".join(nutrition))
        lines.append("")

    lines += [f"💾 _save {recipe['name']}_ to save this"]
    lines += ["🔄 Reply *cook* for another suggestion"]
    return "\n".join(lines)


def format_near_match(recipe: dict, lang: str = "en") -> str:
    missing = recipe.get("missing", [])
    total = recipe.get("match_score", 0) + len(missing)
    return t("near_match_card", lang,
        name=recipe["name"],
        cuisine=recipe.get("cuisine", ""),
        meal_type=recipe.get("meal_type", ""),
        have=recipe["match_score"],
        total=total,
        missing=", ".join(missing)
    )


def format_recipe_with_followup(recipe: dict, user_id: str, missing: list = None, lang: str = "en") -> str:
    lines = []
    if missing:
        lines.append(f"⚠️ *Your pantry is missing:* {', '.join(missing)}")
        lines.append("_You can still try the recipe or grab these on your next shop!_")
        lines.append("")
    recipe_text = format_recipe(recipe, lang=lang)
    lines.append(recipe_text)
    update_user(user_id, {
        "last_suggested_recipe_id": str(recipe["id"]),
        "last_suggested_recipe_name": recipe["name"],
        "last_recipe_text": recipe_text,
        "last_recipe_title": recipe.get("name", ""),
        "last_recipe_meal_type": recipe.get("meal_type"),
        "last_recipe_cuisine": recipe.get("cuisine"),
        "awaiting_cooking_confirmation": True,
    })
    lines.append("")
    lines.append(cooking_followup(recipe["name"], lang))
    # Invite to save
    if lang == "sw":
        lines.append("\n💾 Penda kuhifadhi mapishi haya? Andika *hifadhi*.")
    else:
        lines.append("\n💾 Want to save this recipe? Reply *save*.")
    return "\n".join(lines)


# ── Meal Planning ─────────────────────────────────────────────────────────────

DAYS_EN = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
DAYS_SW = ["Jumatatu", "Jumanne", "Jumatano", "Alhamisi", "Ijumaa", "Jumamosi", "Jumapili"]
DAY_EMOJIS = {"breakfast": "🌅", "lunch": "☀️", "dinner": "🌙"}


def get_week_start() -> str:
    from datetime import date, timedelta
    today = date.today()
    return (today - timedelta(days=today.weekday())).isoformat()


def get_active_meal_plan(user_id: str) -> dict | None:
    try:
        week_start = get_week_start()
        res = supabase.table("meal_plans").select("*").eq("user_id", user_id)\
            .eq("week_start", week_start).eq("status", "active").execute()
        if not res.data:
            return None
        plan = res.data[0]
        items_res = supabase.table("meal_plan_items").select("*")\
            .eq("meal_plan_id", plan["id"]).order("day_of_week").execute()
        plan["items"] = items_res.data or []
        return plan
    except Exception as e:
        log.warning(f"get_active_meal_plan failed: {e}")
        return None


def create_meal_plan_row(user_id: str) -> dict:
    week_start = get_week_start()
    res = supabase.table("meal_plans").upsert(
        {"user_id": user_id, "week_start": week_start, "status": "active"},
        on_conflict="user_id,week_start"
    ).execute()
    plan = res.data[0]
    plan["items"] = []
    return plan


def set_meal_plan_item(plan_id: str, user_id: str, day: int, meal_type: str,
                       recipe_name: str, recipe_id: str = None, recipe_text: str = None):
    supabase.table("meal_plan_items").upsert({
        "meal_plan_id": plan_id, "user_id": user_id,
        "day_of_week": day, "meal_type": meal_type,
        "recipe_name": recipe_name, "recipe_id": recipe_id,
        "recipe_text": recipe_text, "is_custom": recipe_id is None,
    }, on_conflict="meal_plan_id,day_of_week,meal_type").execute()


def generate_meal_plan(user: dict, pantry_names: list[str]) -> str:
    user_id = user["id"]
    lang = user.get("language", "en")
    planned_meals = user.get("planned_meals") or ["dinner"]
    plan = create_meal_plan_row(user_id)
    plan_id = plan["id"]
    days_label = DAYS_SW if lang == "sw" else DAYS_EN
    lines = [f"📅 *{'Ratiba ya Wiki' if lang == 'sw' else 'Your Week Plan'}*", ""]
    for day_idx, day_name in enumerate(days_label):
        day_lines = [f"*{day_name}*"]
        for meal_type in ["breakfast", "lunch", "dinner"]:
            if meal_type not in planned_meals:
                continue
            matches = find_matching_recipes(pantry_names, user, meal_type=meal_type)
            emoji = DAY_EMOJIS[meal_type]
            if matches:
                recipe = random.choice(matches[:5])
                set_meal_plan_item(plan_id, user_id, day_idx, meal_type,
                                   recipe["name"], recipe_id=recipe["id"])
                day_lines.append(f"  {emoji} {recipe['name']}")
            else:
                day_lines.append(f"  {emoji} _({'hakuna' if lang == 'sw' else 'no match'})_")
        lines += day_lines
        lines.append("")
    if lang == "sw":
        lines += ["💡 Andika *badilisha [siku] [chakula] [mapishi]* kubadilisha.",
                  "🛒 Andika *orodha ya ununuzi* kuona unahitaji kununua nini."]
    else:
        lines += ["💡 Type *change [day] [meal] [recipe name]* to swap any meal.",
                  "🛒 Type *shopping list* to see what you need to buy."]
    return "\n".join(lines)


def format_meal_plan(plan: dict, lang: str = "en") -> str:
    items = plan.get("items", [])
    if not items:
        return ("📅 Ratiba yako iko tupu. Andika *panga wiki* kuanza."
                if lang == "sw" else
                "📅 Your meal plan is empty. Type *plan my week* to get started.")
    by_day: dict[int, list] = {}
    for item in items:
        by_day.setdefault(item["day_of_week"], []).append(item)
    days_label = DAYS_SW if lang == "sw" else DAYS_EN
    week_title = "Ratiba ya Wiki Hii" if lang == "sw" else "This Week's Plan"
    lines = [f"📅 *{week_title}*", ""]
    order = ["breakfast", "lunch", "dinner"]
    for day_idx in range(7):
        day_items = by_day.get(day_idx, [])
        if not day_items:
            continue
        lines.append(f"*{days_label[day_idx]}*")
        for item in sorted(day_items, key=lambda x: order.index(x["meal_type"]) if x["meal_type"] in order else 9):
            emoji = DAY_EMOJIS.get(item["meal_type"], "🍽️")
            lines.append(f"  {emoji} {item['recipe_name']}")
        lines.append("")
    return "\n".join(lines)


# ── Shopping List (per-item table) ─────────────────────────────────────────────

def get_shopping_list_items(user_id: str, status: str = "pending") -> list[dict]:
    try:
        res = supabase.table("shopping_list_items").select("*")\
            .eq("user_id", user_id).eq("status", status).order("added_at").execute()
        return res.data or []
    except Exception as e:
        log.warning(f"get_shopping_list_items failed: {e}")
        return []


def add_to_shopping_list(user_id: str, items: list[str],
                         source: str = "manual", source_name: str = None) -> int:
    existing_res = supabase.table("shopping_list_items").select("ingredient_name")\
        .eq("user_id", user_id).eq("status", "pending").execute()
    existing = {r["ingredient_name"].lower() for r in (existing_res.data or [])}
    rows = [{"user_id": user_id, "ingredient_name": item,
              "source": source, "source_name": source_name, "status": "pending"}
            for item in items if item.lower() not in existing]
    if rows:
        supabase.table("shopping_list_items").insert(rows).execute()
    return len(rows)


def mark_shopping_items_bought(user_id: str, item_names: list[str]) -> int:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    count = 0
    for name in item_names:
        res = supabase.table("shopping_list_items")\
            .update({"status": "bought", "bought_at": now})\
            .eq("user_id", user_id).eq("status", "pending")\
            .ilike("ingredient_name", f"%{name}%").execute()
        count += len(res.data or [])
    return count


def generate_shopping_list_from_plan(user_id: str, user: dict) -> str:
    lang = user.get("language", "en")
    plan = get_active_meal_plan(user_id)
    if not plan or not plan.get("items"):
        return ("📅 Huna ratiba ya wiki. Andika *panga wiki* kwanza."
                if lang == "sw" else
                "📅 No meal plan found. Type *plan my week* first.")
    pantry = set(p.lower() for p in get_household_pantry_names(user))
    needed: dict[str, str] = {}
    for item in plan["items"]:
        recipe_id = item.get("recipe_id")
        if not recipe_id:
            continue
        try:
            res = supabase.table("recipe_ingredients").select("ingredients(name)")\
                .eq("recipe_id", recipe_id).execute()
            for ri in (res.data or []):
                ing = ri.get("ingredients")
                if ing and ing.get("name"):
                    name = ing["name"]
                    if name.lower() not in pantry:
                        needed[name] = item["recipe_name"]
        except Exception as e:
            log.warning(f"generate_shopping_list_from_plan: {e}")
    if not needed:
        return ("✅ Pantry yako inakidhi ratiba yako ya wiki!\n_Hakuna kitu cha kununua._"
                if lang == "sw" else
                "✅ Your pantry covers your whole meal plan!\n_Nothing to buy._")
    add_to_shopping_list(user_id, list(needed.keys()), source="meal_plan", source_name="Week plan")
    grouped: dict[str, list[str]] = {}
    for ing in needed:
        grouped.setdefault(categorise_ingredient(ing), []).append(ing)
    lines = [f"🛒 *{'Orodha ya Ununuzi' if lang == 'sw' else 'Shopping List'}*",
             f"_{'Kutoka ratiba ya wiki' if lang == 'sw' else 'From your meal plan'}_", ""]
    for cat in sorted(grouped.keys()):
        lines.append(f"*{cat}*")
        lines += [f"  • {i}" for i in sorted(grouped[cat])]
        lines.append("")
    if lang == "sw":
        lines += ["📸 Piga picha ya risiti baada ya kununua — nitasasisha pantry yako!"]
    else:
        lines += ["📸 Send a photo of your receipt after shopping — I'll update your pantry automatically!"]
    return "\n".join(lines)


def format_shopping_list_status(user_id: str, lang: str = "en") -> str:
    items = get_shopping_list_items(user_id, status="pending")
    if not items:
        return ("🛒 Orodha yako ya ununuzi iko tupu.\n_Andika *ongeza [kitu]* kuongeza._"
                if lang == "sw" else
                "🛒 Your shopping list is empty.\n_Type *add [item] to list* to add something._")
    grouped: dict[str, list] = {}
    for item in items:
        grouped.setdefault(categorise_ingredient(item["ingredient_name"]), []).append(item)
    lines = [f"🛒 *{'Orodha ya Ununuzi' if lang == 'sw' else 'Shopping List'}*", ""]
    for cat in sorted(grouped.keys()):
        lines.append(f"*{cat}*")
        for item in grouped[cat]:
            src = f" _(from {item['source_name']})_" if item.get("source_name") else ""
            lines.append(f"  • {item['ingredient_name']}{src}")
        lines.append("")
    total = len(items)
    if lang == "sw":
        lines += [f"_{total} vitu_ • Piga picha ya risiti au andika *nimemaliza* 📸"]
    else:
        lines += [f"_{total} items_ • Send a receipt photo or type *done shopping* 📸"]
    return "\n".join(lines)


# ── Daily Cook mood flow ────────────────────────────────────────────────────────

def detect_meal_time(eat_hour: int) -> str:
    if 5 <= eat_hour < 11:
        return "breakfast"
    elif 11 <= eat_hour < 15:
        return "lunch"
    else:
        return "dinner"


def handle_mood_query(user: dict, mood_raw: str, meal_type: str = None) -> str:
    from datetime import datetime, timezone
    user_id = user["id"]
    lang = user.get("language", "en")
    pantry = get_household_pantry_names(user)
    if not meal_type:
        eat_hour = (datetime.now(timezone.utc).hour + 3) % 24
        meal_type = detect_meal_time(eat_hour)
    m = mood_raw.lower().strip()
    if any(w in m for w in ["light", "healthy", "fresh", "nyepesi", "salad", "soup"]):
        mood = "light"
    elif any(w in m for w in ["hearty", "heavy", "filling", "stew", "ugali", "nzito"]):
        mood = "hearty"
        if meal_type == "breakfast":
            meal_type = "lunch"
    elif any(w in m for w in ["quick", "fast", "easy", "haraka", "rahisi"]):
        mood = "quick"
    elif any(w in m for w in ["different", "new", "tofauti", "nyingine"]):
        mood = "different"
    else:
        mood = "surprise"
    matches = find_matching_recipes(pantry, user, meal_type=meal_type)
    if mood == "quick":
        matches = [r for r in matches
                   if (r.get("cook_time_minutes") or 60) + (r.get("prep_time_minutes") or 0) <= 30] or matches
    elif mood == "light":
        matches = [r for r in matches if (r.get("calories_per_serving") or 500) < 400] or matches
    elif mood == "different":
        preferred = [c.lower() for c in (user.get("preferred_cuisines") or [])]
        matches = [r for r in matches if (r.get("cuisine") or "").lower() not in preferred] or matches
    if not matches:
        matches = find_near_matches(pantry, user, meal_type=meal_type)
    if not matches:
        return ("😕 Pantry yako haina vitu vya kutosha sasa hivi.\n\n"
                "Andika *ongeza [vitu]* kuongeza pantry yako."
                if lang == "sw" else
                f"😕 Your pantry doesn't have enough for {meal_type} right now.\n\n"
                "Type *add [items]* to stock up.")
    recipe = random.choice(matches[:3])
    update_user(user_id, {"awaiting_mood_response": False, "mood_meal_type": None})
    return format_recipe_with_followup(recipe, user_id, missing=recipe.get("missing"), lang=lang)


# ── Hosting / Party Planning ───────────────────────────────────────────────────

HOSTING_STEPS = {
    1: "occasion",
    2: "guest_count",
    3: "budget",
    4: "dietary",
    5: "meal_types",
}

def start_hosting_flow(user: dict) -> str:
    """Kick off hosting flow — create a draft event row and ask step 1."""
    user_id = user["id"]
    lang = user.get("language", "en")
    sw = lang == "sw"

    # Create a fresh draft hosting event
    try:
        res = supabase.table("hosting_events").insert({
            "user_id": user_id,
            "status": "planning",
        }).execute()
        event_id = res.data[0]["id"]
    except Exception as e:
        log.error(f"start_hosting_flow insert failed: {e}")
        return ("😕 Hitilafu imetokea. Jaribu tena." if sw
                else "😕 Something went wrong starting the hosting planner. Try again!")

    update_user(user_id, {"hosting_step": 1, "hosting_event_id": str(event_id)})

    if sw:
        return (
            "🥳 *Tunapanga karamu!*\n\n"
            "Niambie kuhusu tukio lako.\n\n"
            "1️⃣ *Ni tukio gani?*\n"
            "_(mfano: Krismasi, harusi, birthday, Sunday roast, kawaida tu...)_"
        )
    return (
        "🥳 *Let's plan your hosting!*\n\n"
        "Tell me about your event.\n\n"
        "1️⃣ *What's the occasion?*\n"
        "_(e.g. Christmas, birthday, house party, random Sunday, office lunch...)_"
    )


def handle_hosting_state(user: dict, msg: str) -> str:
    """State machine for the hosting setup conversation."""
    user_id = user["id"]
    lang = user.get("language", "en")
    sw = lang == "sw"
    step = user.get("hosting_step", 1)
    event_id = user.get("hosting_event_id")
    m = msg.strip()

    if not event_id:
        update_user(user_id, {"hosting_step": None})
        return start_hosting_flow(user)

    # ── STEP 1: Occasion ───────────────────────────────────────────────────────
    if step == 1:
        supabase.table("hosting_events").update({"occasion": m}).eq("id", event_id).execute()
        update_user(user_id, {"hosting_step": 2})
        if sw:
            return (
                "👌 *" + m + "*! 🎉\n\n"
                "2️⃣ *Tarehe ya tukio ni lini?*\n"
                "_(mfano: Desemba 25, Jumamosi ijayo, leo, kesho...)_"
            )
        return (
            "👌 *" + m + "*! 🎉\n\n"
            "2️⃣ *When is the event?*\n"
            "_(e.g. December 25, this Saturday, today, tomorrow...)_"
        )

    # ── STEP 2: Event date ─────────────────────────────────────────────────────
    if step == 2:
        from datetime import datetime, date, timedelta
        ml = m.lower().strip()
        event_date: date | None = None

        # Parse common patterns
        today = date.today()
        if re.search(r"leo|today", ml):
            event_date = today
        elif re.search(r"kesho|tomorrow", ml):
            event_date = today + timedelta(days=1)
        elif re.search(r"jumatatu|monday", ml):
            days_ahead = (0 - today.weekday()) % 7 or 7
            event_date = today + timedelta(days=days_ahead)
        elif re.search(r"jumanne|tuesday", ml):
            days_ahead = (1 - today.weekday()) % 7 or 7
            event_date = today + timedelta(days=days_ahead)
        elif re.search(r"jumatano|wednesday", ml):
            days_ahead = (2 - today.weekday()) % 7 or 7
            event_date = today + timedelta(days=days_ahead)
        elif re.search(r"alhamisi|thursday", ml):
            days_ahead = (3 - today.weekday()) % 7 or 7
            event_date = today + timedelta(days=days_ahead)
        elif re.search(r"ijumaa|friday", ml):
            days_ahead = (4 - today.weekday()) % 7 or 7
            event_date = today + timedelta(days=days_ahead)
        elif re.search(r"jumamosi|saturday", ml):
            days_ahead = (5 - today.weekday()) % 7 or 7
            event_date = today + timedelta(days=days_ahead)
        elif re.search(r"jumapili|sunday", ml):
            days_ahead = (6 - today.weekday()) % 7 or 7
            event_date = today + timedelta(days=days_ahead)
        else:
            # Try numeric date formats: 25/12, 25 Dec, Dec 25, 2026-12-25
            for fmt in ("%d/%m/%Y", "%d/%m", "%d %B %Y", "%d %B", "%B %d %Y",
                        "%B %d", "%Y-%m-%d", "%d-%m-%Y"):
                try:
                    parsed = datetime.strptime(m.strip(), fmt)
                    event_date = parsed.replace(
                        year=today.year if parsed.year == 1900 else parsed.year
                    ).date()
                    break
                except ValueError:
                    continue
            # Also try abbreviated months: 25 Dec, 25 Dec 2026
            if not event_date:
                hit = re.search(
                    r"(\d{1,2})\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
                    r"|januari|februari|machi|aprili|mei|juni|julai|agosti|septemba|oktoba|novemba|desemba)",
                    ml
                )
                if hit:
                    month_map = {
                        "jan": 1, "januari": 1, "feb": 2, "februari": 2,
                        "mar": 3, "machi": 3, "apr": 4, "aprili": 4,
                        "may": 5, "mei": 5, "jun": 6, "juni": 6,
                        "jul": 7, "julai": 7, "aug": 8, "agosti": 8,
                        "sep": 9, "septemba": 9, "oct": 10, "oktoba": 10,
                        "nov": 11, "novemba": 11, "dec": 12, "desemba": 12,
                    }
                    day = int(hit.group(1))
                    month = month_map.get(hit.group(2)[:3].lower(), 0) or month_map.get(hit.group(2).lower(), 0)
                    if month:
                        yr = today.year if date(today.year, month, day) >= today else today.year + 1
                        try:
                            event_date = date(yr, month, day)
                        except ValueError:
                            pass

        if not event_date:
            return ("Samahani, sikuelewa tarehe. Jaribu kama *Desemba 25* au *Jumamosi*." if sw
                    else "Sorry, I didn't catch that date. Try something like *December 25* or *this Saturday*.")

        date_str = event_date.isoformat()
        days_away = (event_date - today).days
        supabase.table("hosting_events").update({"event_date": date_str}).eq("id", event_id).execute()
        update_user(user_id, {"hosting_step": 3})

        if days_away == 0:
            days_label = "leo!" if sw else "today!"
        elif days_away == 1:
            days_label = "kesho!" if sw else "tomorrow!"
        else:
            days_label = f"siku {days_away} zinazoenda!" if sw else f"in {days_away} days!"

        date_display = event_date.strftime("%A, %d %B %Y")
        if sw:
            return (
                f"📅 *{date_display}* — {days_label}\n\n"
                "3️⃣ *Wageni wangapi unatarajia?*\n"
                "_(Andika nambari tu, mfano: 20)_"
            )
        return (
            f"📅 *{date_display}* — {days_label}\n\n"
            "3️⃣ *How many guests are you expecting?*\n"
            "_(Just the number, e.g. 20)_"
        )

    # ── STEP 3: Guest count ────────────────────────────────────────────────────
    if step == 3:
        nums = re.findall(r"\d+", m)
        if not nums:
            return ("Samahani, ninahitaji nambari tu. Wageni wangapi?" if sw
                    else "I need a number — how many guests?")
        count = int(nums[0])
        supabase.table("hosting_events").update({"guest_count": count}).eq("id", event_id).execute()
        update_user(user_id, {"hosting_step": 4})
        if sw:
            return (
                f"✅ *Wageni {count}* — vizuri!\n\n"
                "4️⃣ *Je, una bajeti?*\n"
                "_(Andika kiasi kwa Ksh, mfano: *5000* au *500 kwa kichwa* — au andika *hapana* kuruka)_"
            )
        return (
            f"✅ *{count} guests* — noted!\n\n"
            "4️⃣ *Do you have a budget in mind?*\n"
            "_(Enter amount in Ksh, e.g. *5000* or *500 per head* — or type *skip* to skip)_"
        )

    # ── STEP 4: Budget ─────────────────────────────────────────────────────────
    if step == 4:
        ml = m.lower()
        if not re.search(r"skip|hapana|no budget|sijui", ml):
            nums = re.findall(r"[\d,]+", m.replace(",", ""))
            if nums:
                amount = float(re.sub(r"[^\d.]", "", nums[0]))
                b_type = "per_head" if re.search(r"per head|kwa kichwa|each|kila mtu", ml) else "total"
                supabase.table("hosting_events").update(
                    {"budget": amount, "budget_type": b_type}
                ).eq("id", event_id).execute()
        update_user(user_id, {"hosting_step": 5})
        if sw:
            return (
                "5️⃣ *Je, kuna mahitaji maalum ya chakula kwa wageni wako?*\n"
                "_(mfano: hakuna nyama ya nguruwe, mboga tu, wasio na gluten...)_\n\n"
                "_Andika *hapana* kama hakuna_"
            )
        return (
            "5️⃣ *Any dietary requirements for your guests?*\n"
            "_(e.g. no pork, vegetarian options, gluten-free, halal...)_\n\n"
            "_Type *none* if no restrictions_"
        )

    # ── STEP 5: Dietary ────────────────────────────────────────────────────────
    if step == 5:
        ml = m.lower()
        dietary = None if re.search(r"^(none|no|hapana|nope|nothing|hakuna)$", ml) else m
        supabase.table("hosting_events").update({"dietary_notes": dietary}).eq("id", event_id).execute()
        update_user(user_id, {"hosting_step": 6})
        if sw:
            return (
                "6️⃣ *Unataka kupanga nini?* (chagua yote yanayofaa)\n\n"
                "1️⃣ 🍹 Vinywaji & vitafunio\n"
                "2️⃣ 🥗 Starter / saladi\n"
                "3️⃣ 🍖 Mlo mkuu\n"
                "4️⃣ 🍰 Dessert\n"
                "5️⃣ 🍽️ Yote (kamili)\n\n"
                "_Andika nambari, mfano: 1,3,4 au 5 kwa yote_"
            )
        return (
            "6️⃣ *What do you want on the menu?* (pick all that apply)\n\n"
            "1️⃣ 🍹 Drinks & snacks\n"
            "2️⃣ 🥗 Starter / salad\n"
            "3️⃣ 🍖 Main course\n"
            "4️⃣ 🍰 Dessert\n"
            "5️⃣ 🍽️ Full spread (everything)\n\n"
            "_Type numbers e.g. 1,3,4 or 5 for everything_"
        )

    # ── STEP 6: Meal types → ask menu preference ──────────────────────────────
    if step == 6:
        meal_map = {
            "1": "drinks_snacks", "2": "starter", "3": "main", "4": "dessert"
        }
        chosen_nums = re.findall(r"\d", m)
        if "5" in chosen_nums:
            meal_types = list(meal_map.values())
        else:
            meal_types = [meal_map[n] for n in chosen_nums if n in meal_map]
        if not meal_types:
            meal_types = ["main"]
        supabase.table("hosting_events").update({"meal_types": meal_types}).eq("id", event_id).execute()
        update_user(user_id, {"hosting_step": 7})
        if sw:
            return (
                "7️⃣ *Una mpango wa menyu tayari?*\n\n"
                "1️⃣ 🤖 Nipendekezee menyu kamili\n"
                "2️⃣ 📝 Nina menyu yangu — nisaidie tu orodha ya ununuzi\n"
                "3️⃣ 🔀 Nina baadhi ya vyakula — niongezee mengine\n"
            )
        return (
            "7️⃣ *Do you already have a menu in mind?*\n\n"
            "1️⃣ 🤖 Suggest a full menu for me\n"
            "2️⃣ 📝 I have my menu — just help with the shopping list\n"
            "3️⃣ 🔀 I have some dishes — suggest what to add\n"
        )

    # ── STEP 7: Menu mode choice ───────────────────────────────────────────────
    if step == 7:
        ml = m.lower()
        if m == "1" or re.search(r"suggest|nipendekezee|full menu|kamili", ml):
            mode = "suggest"
            supabase.table("hosting_events").update({"menu_mode": mode}).eq("id", event_id).execute()
            update_user(user_id, {"hosting_step": None})
            try:
                ev_res = supabase.table("hosting_events").select("*").eq("id", event_id).single().execute()
                event = ev_res.data
            except Exception as e:
                log.error(f"hosting fetch failed: {e}")
                return ("😕 Hitilafu. Jaribu tena." if sw else "😕 Something went wrong. Try again!")
            return generate_host_menu(user, event)

        elif m == "2" or re.search(r"nina menyu|my menu|own menu|nisaidie.*orodha|already have", ml):
            mode = "own"
            supabase.table("hosting_events").update({"menu_mode": mode}).eq("id", event_id).execute()
            update_user(user_id, {"hosting_step": 8})
            if sw:
                return (
                    "📝 *Nzuri! Niambie menyu yako.*\n\n"
                    "Orodhesha vyakula unavyopanga kupika:\n"
                    "_(mfano: Pilau, Kachumbari, Chicken wings, Cake ya chokoleti)_"
                )
            return (
                "📝 *Great! Tell me your menu.*\n\n"
                "List the dishes you're planning to make:\n"
                "_(e.g. Pilau, Kachumbari, Chicken wings, Chocolate cake)_"
            )

        elif m == "3" or re.search(r"baadhi|some dishes|partial|niongezee|add more|help.*complete", ml):
            mode = "partial"
            supabase.table("hosting_events").update({"menu_mode": mode}).eq("id", event_id).execute()
            update_user(user_id, {"hosting_step": 8})
            if sw:
                return (
                    "🔀 *Sawa! Niambie una nini tayari.*\n\n"
                    "Niambie vyakula unavyovifahamu tayari:\n"
                    "_(mfano: Nina pilau na kachumbari — ninahitaji starter na dessert)_"
                )
            return (
                "🔀 *Sure! Tell me what you've already got.*\n\n"
                "List the dishes you already have sorted:\n"
                "_(e.g. I have pilau and kachumbari sorted — need a starter and dessert)_"
            )
        else:
            return ("Chagua 1, 2 au 3." if sw else "Please choose 1, 2 or 3.")

    # ── STEP 8: User's dishes (own or partial) ─────────────────────────────────
    if step == 8:
        supabase.table("hosting_events").update({"own_dishes": m}).eq("id", event_id).execute()
        update_user(user_id, {"hosting_step": None})
        try:
            ev_res = supabase.table("hosting_events").select("*").eq("id", event_id).single().execute()
            event = ev_res.data
        except Exception as e:
            log.error(f"hosting fetch failed: {e}")
            return ("😕 Hitilafu. Jaribu tena." if sw else "😕 Something went wrong. Try again!")
        mode = event.get("menu_mode", "own")
        if mode == "own":
            return generate_host_shopping_list_from_dishes(user, event)
        else:
            return generate_host_menu_completion(user, event)

    # Fallback — reset
    update_user(user_id, {"hosting_step": None, "hosting_event_id": None})
    return ("Tumeanza upya. Andika *ninataka kupanga karamu* kuanza." if sw
            else "Let's start fresh. Type *I'm hosting* to begin.")


def generate_host_menu(user: dict, event: dict) -> str:
    """Call Claude to generate a full host menu scaled to guest count."""
    lang = user.get("language", "en")
    sw = lang == "sw"
    user_id = user["id"]
    event_id = event["id"]

    occasion = event.get("occasion") or "gathering"
    guests = event.get("guest_count") or 10
    dietary = event.get("dietary_notes") or "none"
    meal_types = event.get("meal_types") or ["main"]
    budget = event.get("budget")
    budget_type = event.get("budget_type", "total")

    meal_labels = {
        "drinks_snacks": "drinks & snacks",
        "starter": "starter / salad",
        "main": "main course",
        "dessert": "dessert",
    }
    meals_str = ", ".join(meal_labels.get(mt, mt) for mt in meal_types)

    budget_str = ""
    if budget:
        if budget_type == "per_head":
            budget_str = f"Budget: Ksh {budget:.0f} per person (total Ksh {budget * guests:.0f})"
        else:
            budget_str = f"Total budget: Ksh {budget:.0f} (Ksh {budget / guests:.0f} per head)"

    prompt = f"""You are Tunapika, an AI kitchen assistant for the Kenyan/East African market.

A user is planning to host and needs a complete menu. Generate a practical, delicious menu for their event.

Event details:
- Occasion: {occasion}
- Number of guests: {guests}
- Courses needed: {meals_str}
- Dietary notes: {dietary}
{budget_str}

Rules:
1. Suggest 2–3 options per course (guests have different tastes)
2. Keep it realistic for a Kenyan home kitchen — no impossible equipment
3. Include at least one crowd-pleaser per course
4. If budget is set, keep dishes realistic within that budget
5. Scale quantities to {guests} guests
6. For each dish, give: dish name, brief description (1 line), and key ingredients needed (5–8 items max)
7. Suggest a simple cook-ahead tip for any dish that can be prepped in advance

Respond ONLY in this exact JSON format:
{{
  "menu_title": "...",
  "courses": [
    {{
      "course": "drinks_snacks|starter|main|dessert",
      "course_label": "Drinks & Snacks|Starter|Main Course|Dessert",
      "dishes": [
        {{
          "name": "...",
          "description": "...",
          "key_ingredients": ["...", "..."],
          "cook_ahead": "..."
        }}
      ]
    }}
  ],
  "host_tip": "One overall hosting tip for this occasion"
}}"""

    if sw:
        prompt += "\n\nRespond in Swahili where natural, but dish names can stay in their original language."

    if not ANTHROPIC_API_KEY:
        return ("😕 Huduma ya AI haipo sasa hivi." if sw
                else "😕 AI service unavailable right now.")

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 1800,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=30,
        )
        raw = resp.json()["content"][0]["text"].strip()
        raw = re.sub(r"```json|```", "", raw).strip()
        menu_data = json.loads(raw)
    except Exception as e:
        log.error(f"generate_host_menu AI failed: {e}")
        return ("😕 Sikuweza kutengeneza menyu. Jaribu tena!" if sw
                else "😕 Couldn't generate the menu. Please try again!")

    # Save generated menu to DB
    try:
        supabase.table("hosting_events").update({
            "generated_menu": menu_data
        }).eq("id", event_id).execute()
    except Exception as e:
        log.error(f"hosting_events menu save failed: {e}")

    return format_host_menu(menu_data, event, user, lang)


def format_host_menu(menu_data: dict, event: dict, user: dict, lang: str = "en") -> str:
    """Format the generated host menu into a WhatsApp-friendly message."""
    sw = lang == "sw"
    guests = event.get("guest_count", 10)
    occasion = event.get("occasion", "")
    is_premium = user.get("tier") == "premium"

    title = menu_data.get("menu_title", "Your Hosting Menu")
    lines = [f"🎉 *{title}*", f"_{guests} guests" + (f" • {occasion}" if occasion else "") + "_", ""]

    for course in menu_data.get("courses", []):
        course_label = course.get("course_label", course.get("course", "").replace("_", " ").title())
        lines.append(f"━━━ *{course_label}* ━━━")
        for dish in course.get("dishes", []):
            lines.append(f"\n🍽️ *{dish['name']}*")
            lines.append(f"_{dish.get('description', '')}_")
            ingredients = dish.get("key_ingredients", [])
            if ingredients:
                lines.append("Ingredients: " + ", ".join(ingredients))
            cook_ahead = dish.get("cook_ahead", "")
            if cook_ahead and cook_ahead.lower() not in ("none", "n/a", "-", ""):
                lines.append(f"⏰ _Cook-ahead: {cook_ahead}_")
        lines.append("")

    host_tip = menu_data.get("host_tip", "")
    if host_tip:
        lines.append(f"💡 *Host tip:* _{host_tip}_")
        lines.append("")

    if is_premium:
        lines.append("─────────────────────")
        lines.append("What would you like to do next?\n"
                     "🛒 *shopping list* — get a scaled list for all dishes\n"
                     "✏️ *change [dish]* — swap any dish\n"
                     "📋 *cook ahead schedule* — plan what to prep which day")
    else:
        lines.append("─────────────────────")
        if sw:
            lines.append("⭐ *Pata orodha ya ununuzi iliyopimwa kwa wageni wako na ratiba ya kupika — Premium Ksh 299/mwezi*")
            lines.append("_Andika *upgrade* kuanza_")
        else:
            lines.append("⭐ *Get a fully scaled shopping list + cook-ahead schedule — Premium Ksh 299/month*")
            lines.append("_Type *upgrade* to unlock_")

    return "\n".join(lines)


def generate_host_shopping_list_from_dishes(user: dict, event: dict) -> str:
    """User provided their own full menu — go straight to scaled shopping list."""
    lang = user.get("language", "en")
    sw = lang == "sw"
    user_id = user["id"]
    event_id = event["id"]
    is_premium = user.get("tier") == "premium"
    guests = event.get("guest_count", 10)
    occasion = event.get("occasion", "gathering")
    dietary = event.get("dietary_notes") or "none"
    own_dishes = event.get("own_dishes", "")

    if not is_premium:
        if sw:
            return (
                f"📝 *Menyu yako:*\n_{own_dishes}_\n\n"
                f"⭐ *Pata orodha ya ununuzi iliyopimwa kwa wageni {guests} — Premium Ksh 299/mwezi*\n"
                "_Andika *upgrade* kuanza_"
            )
        return (
            f"📝 *Your menu:*\n_{own_dishes}_\n\n"
            f"⭐ *Get a fully scaled shopping list for {guests} guests — Premium Ksh 299/month*\n"
            "_Type *upgrade* to unlock_"
        )

    prompt = f"""You are a smart kitchen assistant for the Kenyan/East African market.

A user is hosting {guests} people for {occasion}.
Dietary notes: {dietary}

Their planned menu:
{own_dishes}

Your job:
1. Identify all ingredients needed across ALL their dishes
2. Scale quantities for {guests} guests
3. Group by supermarket category: Proteins, Vegetables & Fruits, Dairy & Eggs, Grains & Starches, Spices & Condiments, Drinks, Other
4. Flag anything that benefits from advance prep

Respond ONLY in this exact JSON format:
{{
  "categories": [
    {{
      "name": "Proteins",
      "items": [
        {{"ingredient": "Chicken", "quantity": "3 kg", "note": "marinate night before"}}
      ]
    }}
  ],
  "pantry_check": ["salt", "oil", "sugar"],
  "host_tip": "One practical tip for this specific menu"
}}"""

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 1200,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=25,
        )
        raw = resp.json()["content"][0]["text"].strip()
        raw = re.sub(r"```json|```", "", raw).strip()
        list_data = json.loads(raw)
    except Exception as e:
        log.error(f"generate_host_shopping_list_from_dishes failed: {e}")
        return ("😕 Sikuweza kutengeneza orodha. Jaribu tena!" if sw
                else "😕 Couldn't generate the shopping list. Try again!")

    # Save to shopping_list_items
    items_to_insert = []
    for cat in list_data.get("categories", []):
        for item in cat.get("items", []):
            items_to_insert.append({
                "user_id": user_id,
                "ingredient_name": item["ingredient"],
                "quantity": item.get("quantity", ""),
                "source": "hosting",
                "source_name": occasion,
                "status": "pending",
            })
    if items_to_insert:
        try:
            supabase.table("shopping_list_items").insert(items_to_insert).execute()
        except Exception as e:
            log.error(f"hosting own-menu shopping insert failed: {e}")

    lines = [
        f"🛒 *Shopping List for {guests} Guests*",
        f"_{occasion}_",
        f"📝 _Based on: {own_dishes[:80]}{'...' if len(own_dishes) > 80 else ''}_",
        "",
    ]
    for cat in list_data.get("categories", []):
        lines.append(f"*{cat['name']}*")
        for item in cat.get("items", []):
            note = f" _{item['note']}_" if item.get("note") else ""
            lines.append(f"  • {item['ingredient']} — {item.get('quantity', '')}{note}")
        lines.append("")
    pantry_check = list_data.get("pantry_check", [])
    if pantry_check:
        lines.append(f"🏠 *Check pantry first:* {', '.join(pantry_check)}")
        lines.append("")
    host_tip = list_data.get("host_tip", "")
    if host_tip:
        lines.append(f"💡 *Tip:* _{host_tip}_")
        lines.append("")
    lines.append("✅ _List added to your shopping list — type *shopping list* to view anytime_")
    return "\n".join(lines)


def generate_host_menu_completion(user: dict, event: dict) -> str:
    """User has some dishes — suggest what's missing to complete the spread."""
    lang = user.get("language", "en")
    sw = lang == "sw"
    user_id = user["id"]
    event_id = event["id"]
    is_premium = user.get("tier") == "premium"
    guests = event.get("guest_count", 10)
    occasion = event.get("occasion", "gathering")
    dietary = event.get("dietary_notes") or "none"
    own_dishes = event.get("own_dishes", "")
    meal_types = event.get("meal_types") or ["main"]
    meal_labels = {
        "drinks_snacks": "drinks & snacks", "starter": "starter / salad",
        "main": "main course", "dessert": "dessert",
    }
    meals_str = ", ".join(meal_labels.get(mt, mt) for mt in meal_types)

    prompt = f"""You are Tunapika, an AI kitchen assistant for the Kenyan/East African market.

A user is hosting {guests} people for {occasion}.
They want these courses covered: {meals_str}
Dietary notes: {dietary}

What they already have sorted:
{own_dishes}

Your job:
1. Identify which courses are already covered by their dishes
2. Suggest 2 options for each MISSING course to complete the spread
3. Keep suggestions complementary to what they already have
4. Keep it practical for a Kenyan home kitchen

Respond ONLY in this JSON format:
{{
  "already_covered": ["main"],
  "suggestions": [
    {{
      "course": "dessert",
      "course_label": "Dessert",
      "dishes": [
        {{
          "name": "...",
          "description": "...",
          "key_ingredients": ["...", "..."],
          "cook_ahead": "..."
        }}
      ]
    }}
  ],
  "host_tip": "One tip that ties the whole menu together"
}}"""

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 1200,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=25,
        )
        raw = resp.json()["content"][0]["text"].strip()
        raw = re.sub(r"```json|```", "", raw).strip()
        completion_data = json.loads(raw)
    except Exception as e:
        log.error(f"generate_host_menu_completion failed: {e}")
        return ("😕 Sikuweza kukamilisha menyu. Jaribu tena!" if sw
                else "😕 Couldn't complete the menu. Try again!")

    already = completion_data.get("already_covered", [])
    suggestions = completion_data.get("suggestions", [])
    lines = [f"🎉 *Completing Your Menu for {guests} Guests*", f"_{occasion}_", ""]

    if already:
        already_labels = [meal_labels.get(c, c) for c in already]
        lines.append(("✅ *Tayari una:* " if sw else "✅ *Already covered:* ") + ", ".join(already_labels))
        lines.append(f"  _{own_dishes[:100]}{'...' if len(own_dishes) > 100 else ''}_")
        lines.append("")

    if suggestions:
        lines.append("💡 *Mapendekezo ya kukamilisha menyu yako:*" if sw
                     else "💡 *Suggestions to complete your spread:*")
        lines.append("")
        for course in suggestions:
            lines.append(f"━━━ *{course.get('course_label', '')}* ━━━")
            for dish in course.get("dishes", []):
                lines.append(f"\n🍽️ *{dish['name']}*")
                lines.append(f"_{dish.get('description', '')}_")
                ings = dish.get("key_ingredients", [])
                if ings:
                    lines.append("Ingredients: " + ", ".join(ings))
                ca = dish.get("cook_ahead", "")
                if ca and ca.lower() not in ("none", "n/a", "-", ""):
                    lines.append(f"⏰ _Cook-ahead: {ca}_")
            lines.append("")

    host_tip = completion_data.get("host_tip", "")
    if host_tip:
        lines.append(f"💡 *Host tip:* _{host_tip}_")
        lines.append("")

    # Save for shopping list later
    try:
        supabase.table("hosting_events").update({
            "generated_menu": {"own_dishes": own_dishes, "courses": suggestions, "host_tip": host_tip}
        }).eq("id", event_id).execute()
    except Exception as e:
        log.error(f"hosting partial menu save failed: {e}")

    lines.append("─────────────────────")
    if is_premium:
        lines.append("🛒 Type *hosting shopping list* to get a scaled list covering your whole menu\n"
                     "📋 Type *cook ahead schedule* to plan your prep day by day"
                     if lang == "en" else
                     "🛒 *Andika* hosting shopping list *kupata orodha ya ununuzi iliyopimwa kwa wageni wote*\n"
                     "📋 *Andika* cook ahead schedule *kupanga ratiba ya kupika mapema*")
    else:
        lines.append(("⭐ *Get a fully scaled shopping list for all your guests — Premium Ksh 299/month*\n"
                      "_Type *upgrade* to unlock_") if lang == "en" else
                     ("⭐ *Pata orodha ya ununuzi iliyopimwa kwa wageni wako wote — Premium Ksh 299/mwezi*\n"
                      "_Andika *upgrade* kuanza_"))
    return "\n".join(lines)


def generate_host_shopping_list(user: dict, event_id: str) -> str:
    """Generate and save a scaled shopping list for a hosting event (Premium)."""
    lang = user.get("language", "en")
    sw = lang == "sw"
    user_id = user["id"]

    if user.get("tier") != "premium":
        return ("⭐ Orodha ya ununuzi kwa karamu ni ya Premium tu. Andika *upgrade*." if sw
                else "⭐ Scaled shopping lists for hosting events are Premium only. Type *upgrade* to unlock.")

    try:
        ev_res = supabase.table("hosting_events").select("*").eq(
            "id", event_id).eq("user_id", user_id).single().execute()
        event = ev_res.data
    except Exception:
        return ("😕 Sikupata tukio la karamu. Anza upya na *ninataka kupanga karamu*." if sw
                else "😕 Couldn't find your hosting event. Start fresh with *I'm hosting*.")

    menu_data = event.get("generated_menu")
    if not menu_data:
        return ("😕 Tengeneza menyu kwanza kabla ya orodha ya ununuzi." if sw
                else "😕 Generate a menu first before the shopping list.")

    guests = event.get("guest_count", 10)
    occasion = event.get("occasion", "gathering")

    # Collect all key ingredients from the menu
    all_ingredients: list[str] = []
    for course in menu_data.get("courses", []):
        for dish in course.get("dishes", []):
            all_ingredients.extend(dish.get("key_ingredients", []))

    # Deduplicate
    seen: set = set()
    unique_ingredients = []
    for ing in all_ingredients:
        k = ing.lower().strip()
        if k not in seen:
            seen.add(k)
            unique_ingredients.append(ing)

    # Ask Claude to scale + categorise
    prompt = f"""You are a smart kitchen assistant. The user is hosting {guests} people for {occasion}.

Here are the key ingredients needed across all dishes on their menu:
{', '.join(unique_ingredients)}

Your job:
1. Scale the quantities to serve {guests} guests (assume average portions)
2. Group by supermarket category: Proteins, Vegetables & Fruits, Dairy & Eggs, Grains & Starches, Spices & Condiments, Drinks, Other
3. Output ONLY valid JSON — no extra text:
{{
  "categories": [
    {{
      "name": "Proteins",
      "items": [
        {{"ingredient": "Chicken", "quantity": "3 kg", "note": "can be prepped day before"}}
      ]
    }}
  ],
  "pantry_check": ["salt", "oil", "sugar"]
}}"""

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 1200,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=25,
        )
        raw = resp.json()["content"][0]["text"].strip()
        raw = re.sub(r"```json|```", "", raw).strip()
        list_data = json.loads(raw)
    except Exception as e:
        log.error(f"generate_host_shopping_list AI failed: {e}")
        return ("😕 Sikuweza kutengeneza orodha. Jaribu tena!" if sw
                else "😕 Couldn't generate the shopping list. Try again!")

    # Save items to shopping_list_items table
    items_to_insert = []
    for cat in list_data.get("categories", []):
        for item in cat.get("items", []):
            items_to_insert.append({
                "user_id": user_id,
                "ingredient_name": item["ingredient"],
                "quantity": item.get("quantity", ""),
                "source": "hosting",
                "source_name": occasion,
                "status": "pending",
            })
    if items_to_insert:
        try:
            supabase.table("shopping_list_items").insert(items_to_insert).execute()
        except Exception as e:
            log.error(f"hosting shopping list insert failed: {e}")

    # Format output
    lines = [f"🛒 *Shopping List for {guests} Guests*", f"_{occasion}_", ""]
    for cat in list_data.get("categories", []):
        lines.append(f"*{cat['name']}*")
        for item in cat.get("items", []):
            note = f" _{item['note']}_" if item.get("note") else ""
            lines.append(f"  • {item['ingredient']} — {item.get('quantity', '')}{note}")
        lines.append("")

    pantry_check = list_data.get("pantry_check", [])
    if pantry_check:
        lines.append(f"🏠 *Check your pantry first:* {', '.join(pantry_check)}")
        lines.append("")

    lines.append("✅ _List added to your shopping list — type *shopping list* to view anytime_")
    return "\n".join(lines)


def generate_cook_ahead_schedule(user: dict, event: dict) -> str:
    """Generate a cook-ahead prep schedule working backwards from event_date (Premium)."""
    lang = user.get("language", "en")
    sw = lang == "sw"
    user_id = user["id"]

    if user.get("tier") != "premium":
        return (
            "⭐ *Ratiba ya kupika mapema ni ya Premium tu.*\n\n"
            "Pata Premium kwa Ksh 299/mwezi — andika *upgrade*." if sw else
            "⭐ *Cook-ahead schedules are a Premium feature.*\n\n"
            "Unlock Premium for Ksh 299/month — type *upgrade*."
        )

    from datetime import date, timedelta

    event_date_raw = event.get("event_date")
    if not event_date_raw:
        return (
            "😕 Sijui tarehe ya tukio lako. Anza upya na *ninataka kupanga karamu* ili niweke tarehe." if sw
            else "😕 I don't have the date for your event. Start a new plan with *I'm hosting* to set the date."
        )

    try:
        event_date = date.fromisoformat(str(event_date_raw))
    except ValueError:
        return ("😕 Tarehe si sahihi. Jaribu tena." if sw else "😕 Invalid event date. Try again.")

    today = date.today()
    days_away = (event_date - today).days

    menu_data = event.get("generated_menu")
    own_dishes = event.get("own_dishes", "")
    occasion = event.get("occasion", "gathering")
    guests = event.get("guest_count", 10)
    dietary = event.get("dietary_notes") or "none"

    # Build menu description for the prompt
    if menu_data and menu_data.get("courses"):
        dish_list = []
        for course in menu_data["courses"]:
            for dish in course.get("dishes", []):
                dish_list.append(dish.get("name", ""))
        menu_desc = ", ".join(d for d in dish_list if d)
    elif own_dishes:
        menu_desc = own_dishes
    else:
        return (
            "😕 Ninahitaji menyu yako kwanza ili nifanye ratiba ya kupika mapema." if sw
            else "😕 I need your menu first to create a cook-ahead schedule."
        )

    # Build timeline buckets based on days_away
    if days_away >= 3:
        timeline_note = "The event is in {days} days so there is time to spread prep across multiple days.".format(
            days=days_away)
    elif days_away == 2:
        timeline_note = "The event is in 2 days — moderate prep window."
    elif days_away == 1:
        timeline_note = "The event is TOMORROW — focus on what can genuinely be done tonight."
    else:
        timeline_note = "The event is TODAY — only include immediate day-of tasks."

    prompt = f"""You are an expert catering chef helping someone host {guests} guests for {occasion}.
Dietary notes: {dietary}
Menu: {menu_desc}
Event date: {event_date.strftime('%A, %d %B %Y')} ({days_away} days away from today)
{timeline_note}

Create a detailed cook-ahead schedule. For each prep task include:
- WHAT to do (specific action)
- HOW LONG it takes
- STORAGE INSTRUCTIONS: exactly how to store it (fridge or freezer, what container type, how long it keeps, any reheating tip)

Group tasks into these time buckets (only include buckets that apply given the days available):
- "3+ days before": dry prep, marinades, spice blends, stocks
- "day before": slow-cook items, doughs, sauces, marinating proteins
- "morning of event": roasting, baking, early assembly
- "1-2 hours before": final cooking, reheating, plating prep
- "just before serving": garnishes, dressing salads, final seasoning

Also include a DAY-OF TIMELINE showing what order to do things on the event day with estimated times (work backwards from serving time — assume 1pm lunch or 7pm dinner unless it's a specific meal type).

Output ONLY valid JSON:
{{
  "schedule": [
    {{
      "bucket": "day before",
      "tasks": [
        {{
          "task": "Marinate the chicken overnight",
          "duration": "15 min active",
          "storage": {{
            "method": "fridge",
            "container": "covered bowl or zip-lock bag",
            "keeps": "up to 24 hours",
            "tip": "Remove from fridge 30 min before cooking to come to room temp"
          }}
        }}
      ]
    }}
  ],
  "day_of_timeline": [
    {{"time": "9:00 AM", "task": "Start rice cooker and prep garnishes"}},
    {{"time": "11:30 AM", "task": "Remove chicken from fridge to temper"}}
  ],
  "tips": ["One pro tip relevant to this menu"]
}}"""

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 1800,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=30,
        )
        raw = resp.json()["content"][0]["text"].strip()
        raw = re.sub(r"```json|```", "", raw).strip()
        sched_data = json.loads(raw)
    except Exception as e:
        log.error(f"generate_cook_ahead_schedule AI failed: {e}")
        return ("😕 Sikuweza kutengeneza ratiba. Jaribu tena!" if sw
                else "😕 Couldn't generate the schedule. Please try again!")

    # Save to hosting_events for reference
    try:
        supabase.table("hosting_events").update(
            {"cook_ahead_schedule": sched_data}
        ).eq("id", event["id"]).execute()
    except Exception as e:
        log.error(f"cook_ahead save failed: {e}")

    # Format output
    date_display = event_date.strftime("%A, %d %B %Y")
    if days_away == 0:
        days_label = "— *today!*" if not sw else "— *leo!*"
    elif days_away == 1:
        days_label = "— *tomorrow*" if not sw else "— *kesho*"
    else:
        days_label = f"— *{days_away} days away*" if not sw else f"— *siku {days_away} zinazoenda*"

    if sw:
        lines = [
            f"👨‍🍳 *Ratiba ya Kupika Mapema*",
            f"📅 {date_display} {days_label}",
            f"👥 Wageni: {guests} | 🎉 {occasion}",
            "",
        ]
    else:
        lines = [
            f"👨‍🍳 *Cook-Ahead Schedule*",
            f"📅 {date_display} {days_label}",
            f"👥 {guests} guests | 🎉 {occasion}",
            "",
        ]

    bucket_emoji = {
        "3+ days before": "📦",
        "day before": "🌙",
        "morning of event": "🌅",
        "1-2 hours before": "⏰",
        "just before serving": "🍽️",
    }

    for bucket in sched_data.get("schedule", []):
        bname = bucket.get("bucket", "")
        emoji = bucket_emoji.get(bname, "🔪")
        lines.append(f"{emoji} *{bname.upper()}*")
        for task in bucket.get("tasks", []):
            lines.append(f"\n• *{task.get('task', '')}*")
            if task.get("duration"):
                lines.append(f"  ⏱ {task['duration']}")
            storage = task.get("storage", {})
            if storage:
                method = storage.get("method", "fridge")
                container = storage.get("container", "")
                keeps = storage.get("keeps", "")
                tip = storage.get("tip", "")
                method_icon = "🧊" if method == "freezer" else "❄️"
                storage_line = f"  {method_icon} Store in *{container}* in the {method}"
                if keeps:
                    storage_line += f" — keeps {keeps}"
                lines.append(storage_line)
                if tip:
                    lines.append(f"  💡 _{tip}_")
        lines.append("")

    # Day-of timeline
    timeline = sched_data.get("day_of_timeline", [])
    if timeline:
        lines.append("📋 *DAY-OF TIMELINE*")
        for entry in timeline:
            lines.append(f"  {entry.get('time', '')} — {entry.get('task', '')}")
        lines.append("")

    # Pro tips
    tips = sched_data.get("tips", [])
    if tips:
        lines.append("💡 *Pro tip:*")
        for tip in tips:
            lines.append(f"_{tip}_")
        lines.append("")

    lines.append("✅ _Schedule saved! Reply *hosting shopping list* for your scaled grocery list._")
    return "\n".join(lines)


# ── AI Recipe Generation ───────────────────────────────────────────────────────

def generate_ai_recipe(pantry_names: list[str], user: dict, meal_type: str = None) -> dict | None:
    if not ANTHROPIC_API_KEY:
        return None

    lang = user.get("language", "en")
    allergies = ", ".join(user.get("allergies") or []) or "none"
    disliked = ", ".join(user.get("disliked_meals") or []) or "none"
    budget = user.get("budget", "medium")
    meal_label = meal_type or "any meal"
    pantry_str = ", ".join(pantry_names)

    # Build cooking equipment context
    cooking_method = user.get("cooking_method") or "gas"
    appliances = user.get("appliances") or []
    method_labels = {
        "gas": "a gas cooker",
        "electric": "an electric cooker/hotplate",
        "jiko": "a charcoal jiko",
        "mixed": "a gas cooker and charcoal jiko",
    }
    method_desc = method_labels.get(cooking_method, "a gas cooker")
    if appliances:
        appliance_labels = {
            "freezer": "freezer", "oven": "oven", "blender": "blender",
            "microwave": "microwave", "air_fryer": "air fryer",
            "pressure_cooker": "pressure cooker", "outdoor_jiko": "outdoor charcoal jiko",
        }
        appliance_list = ", ".join(appliance_labels.get(a, a) for a in appliances)
        equip_context = f"The user cooks on {method_desc} and also has: {appliance_list}."
    else:
        equip_context = f"The user cooks on {method_desc} and has no special appliances."

    prompt = f"""You are a professional Kenyan chef and nutritionist.

Create a delicious {meal_label} recipe using ONLY these available ingredients: {pantry_str}

User preferences:
- Allergies/restrictions: {allergies}
- Dislikes: {disliked}
- Budget: {budget}
- Language: {"Kiswahili" if lang == "sw" else "English"}

Cooking equipment: {equip_context}
IMPORTANT: Only suggest cooking methods the user's equipment supports. Do NOT suggest oven-baking if they have no oven, do NOT suggest blending without a blender, etc.

Requirements:
- Use primarily Kenyan cooking styles and flavours
- Must be practical and realistic to cook at home with the equipment listed above
- Include accurate nutrition estimates
- Keep instructions clear and simple

Respond ONLY with valid JSON (no markdown):
{{
  "name": "Recipe Name",
  "description": "One sentence description",
  "instructions": "Step 1.\\nStep 2.\\nStep 3.",
  "prep_time_minutes": 10,
  "cook_time_minutes": 20,
  "servings": 4,
  "difficulty": "easy",
  "meal_type": "{meal_type or "dinner"}",
  "cuisine": "Kenyan",
  "calories_per_serving": 350,
  "protein_g": 25.0,
  "carbs_g": 40.0,
  "fat_g": 12.0,
  "ingredients_used": ["ingredient1", "ingredient2"]
}}"""

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": 800,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=15,
        )
        text = resp.json()["content"][0]["text"].strip()
        text = re.sub(r"```json|```", "", text).strip()
        data = json.loads(text)
        log.info(f"🤖 AI generated recipe: {data.get('name')}")

        insert = supabase.table("recipes").insert({
            "name": data["name"],
            "description": data.get("description", ""),
            "instructions": data.get("instructions", ""),
            "prep_time_minutes": data.get("prep_time_minutes"),
            "cook_time_minutes": data.get("cook_time_minutes"),
            "servings": data.get("servings", 4),
            "difficulty": data.get("difficulty", "easy"),
            "meal_type": data.get("meal_type", meal_type or "dinner"),
            "cuisine": data.get("cuisine", "Kenyan"),
            "calories_per_serving": data.get("calories_per_serving"),
            "protein_g": data.get("protein_g"),
            "carbs_g": data.get("carbs_g"),
            "fat_g": data.get("fat_g"),
            "is_ai_generated": True,
            "is_approved": True,
        }).execute()

        if not insert.data:
            return None

        recipe = insert.data[0]

        for ing_name in data.get("ingredients_used", []):
            ing = find_ingredient_by_name(ing_name)
            if ing:
                try:
                    supabase.table("recipe_ingredients").insert({
                        "recipe_id": recipe["id"],
                        "ingredient_id": ing["id"],
                    }).execute()
                except Exception:
                    pass

        full = supabase.table("recipes").select(
            "id, name, description, instructions, cuisine, meal_type, "
            "prep_time_minutes, cook_time_minutes, servings, difficulty, "
            "calories_per_serving, protein_g, carbs_g, fat_g, is_ai_generated, "
            "recipe_ingredients(ingredients(name))"
        ).eq("id", recipe["id"]).execute()

        return full.data[0] if full.data else None

    except Exception as e:
        err = str(e).lower()
        if "credit" in err or "billing" in err or "balance" in err:
            log.warning("Anthropic credits exhausted")
        else:
            log.warning(f"AI recipe generation failed: {e}")
        return None


# ── Shopping List ──────────────────────────────────────────────────────────────

def get_shopping_list(user_id: str) -> dict | None:
    res = supabase.table("shopping_lists").select("*").eq("user_id", user_id).eq("is_complete", False).order("created_at", desc=True).limit(1).execute()
    return res.data[0] if res.data else None


def create_shopping_list(user_id: str, items: list[str], name: str = "Shopping List") -> dict:
    res = supabase.table("shopping_lists").insert({
        "user_id": user_id,
        "name": name,
        "items": json.dumps(items),
    }).execute()
    return res.data[0] if res.data else {}


def format_shopping_list(items: list[str], name: str = "Shopping List", lang: str = "en") -> str:
    """Category-grouped shopping list. Pantry subtraction happens before calling this."""
    if not items:
        return ("🎉 You already have everything!\n\nReply *cook* to start cooking."
                if lang == "en" else
                "🎉 Una kila kitu! Andika *cook* kuanza kupika.")

    # Group by category
    grouped: dict[str, list[str]] = {}
    for item in items:
        cat = categorise_ingredient(item)
        grouped.setdefault(cat, []).append(item)

    header = t("shopping_list_header", lang, name=name, count=len(items))
    lines = [header, ""]
    for cat in sorted(grouped.keys()):
        lines.append(f"*{cat}*")
        lines += [f"  ☐ {i}" for i in sorted(grouped[cat])]
        lines.append("")

    lines.append(t("shopping_list_footer", lang))
    return "\n".join(lines)


def shopping_list_for_recipe(recipe_name: str, user_id: str, pantry_names: list[str]) -> str:
    """Generate a smart shopping list for a recipe, subtracting pantry items."""
    res = supabase.table("recipes").select(
        "id, name, recipe_ingredients(ingredients(name))"
    ).ilike("name", f"%{recipe_name.strip()}%").execute()

    if not res.data:
        return f"❌ Couldn't find *{recipe_name}*. Try the exact recipe name."

    recipe = res.data[0]
    all_ingredients = [
        ri["ingredients"]["name"]
        for ri in recipe.get("recipe_ingredients", [])
        if ri.get("ingredients") and ri["ingredients"].get("name")
    ]
    pantry_lower = {p.lower() for p in pantry_names}
    need_to_buy = [i for i in all_ingredients if i.lower() not in pantry_lower]
    already_have = [i for i in all_ingredients if i.lower() in pantry_lower]

    if not need_to_buy:
        return f"🎉 You already have everything for *{recipe['name']}*!\n\nReply *cook* to get the recipe."

    create_shopping_list(user_id, need_to_buy, f"For {recipe['name']}")
    result = format_shopping_list(need_to_buy, f"For {recipe['name']}")
    if already_have:
        result += f"\n\n✅ _Already in pantry: {', '.join(already_have)}_"
    return result


# ── Nutrition Summary ──────────────────────────────────────────────────────────

def get_nutrition_summary(user_id: str, lang: str = "en", user: dict = None) -> str:
    res = (
        supabase.table("user_recipe_suggestions")
        .select("recipes(name, calories_per_serving, protein_g, carbs_g, fat_g), shown_at")
        .eq("user_id", user_id)
        .order("shown_at", desc=True)
        .limit(14)
        .execute()
    )

    recipes = [r["recipes"] for r in res.data if r.get("recipes") and r["recipes"].get("calories_per_serving")]
    if not recipes:
        return t("nutrition_empty", lang)

    count = len(recipes)
    total_cal = sum(r["calories_per_serving"] for r in recipes)
    total_protein = sum(float(r["protein_g"] or 0) for r in recipes)
    total_carbs = sum(float(r["carbs_g"] or 0) for r in recipes)
    total_fat = sum(float(r["fat_g"] or 0) for r in recipes)

    avg_cal = total_cal // count
    avg_protein = total_protein / count
    avg_carbs = total_carbs / count
    avg_fat = total_fat / count

    # Daily reference values (approximate adult)
    CAL_TARGET = 2000
    PROTEIN_TARGET = 50
    CARBS_TARGET = 275
    FAT_TARGET = 78

    # Health goal context
    health_goals = []
    if user:
        health_goals = user.get("health_goals") or []

    goal_tip = ""
    if "1" in health_goals or "weight loss" in " ".join(health_goals).lower():
        if avg_cal > 600:
            goal_tip = "💡 _Tip: Your meals avg high calories. Try more veggies and lean protein._"
        else:
            goal_tip = "✅ _Good calorie control for your weight loss goal!_"
    elif "2" in health_goals or "muscle" in " ".join(health_goals).lower():
        if avg_protein < 25:
            goal_tip = "💡 _Tip: Boost protein — add eggs, beans, chicken or fish to meals._"
        else:
            goal_tip = "✅ _Great protein intake for muscle building!_"
    elif "3" in health_goals or "balanced" in " ".join(health_goals).lower():
        goal_tip = "✅ _Your macros look balanced. Keep it up!_"

    # Simple balance score (0–5 stars)
    score = 0
    if avg_cal <= CAL_TARGET * 0.4: score += 1
    if avg_protein >= PROTEIN_TARGET * 0.4: score += 1
    if avg_carbs <= CARBS_TARGET * 0.5: score += 1
    if avg_fat <= FAT_TARGET * 0.4: score += 1
    if count >= 5: score += 1
    stars = "⭐" * score + "☆" * (5 - score)

    sw = lang == "sw"
    if sw:
        lines = [
            "📊 *Muhtasari wa Lishe Yako*",
            f"_Kulingana na milo yako {count} ya hivi karibuni_", "",
            f"🔥 Kalori wastani: *{avg_cal} kcal/mlo*",
            f"💪 Protini wastani: *{avg_protein:.0f}g/mlo*",
            f"🌾 Wanga wastani: *{avg_carbs:.0f}g/mlo*",
            f"🥑 Mafuta wastani: *{avg_fat:.0f}g/mlo*", "",
            f"⚖️ Alama ya usawa: {stars}", "",
            "🍽️ Milo ya hivi karibuni:",
        ]
        lines += [f"  • {r['name']}" for r in recipes[:5]]
        if goal_tip:
            lines += ["", goal_tip]
        lines += ["", "_Jibu *cook* kupata mapendekezo mapya!_"]
    else:
        lines = [
            "📊 *Your Nutrition Summary*",
            f"_Based on your last {count} meals_", "",
            f"🔥 Avg calories: *{avg_cal} kcal/meal*",
            f"💪 Avg protein: *{avg_protein:.0f}g/meal*",
            f"🌾 Avg carbs: *{avg_carbs:.0f}g/meal*",
            f"🥑 Avg fat: *{avg_fat:.0f}g/meal*", "",
            f"⚖️ Balance score: {stars}", "",
            "🍽️ Recent meals:",
        ]
        lines += [f"  • {r['name']}" for r in recipes[:5]]
        if goal_tip:
            lines += ["", goal_tip]
        lines += ["", "_Reply *cook* for a new recipe suggestion!_"]

    return "\n".join(lines)


# ── Abuse filter ──────────────────────────────────────────────────────────────

def is_abusive(message: str) -> bool:
    """Check message against local blocklist and DB blocked phrases."""
    m = message.lower()
    if any(word in m for word in LOCAL_BLOCKED):
        return True
    try:
        res = supabase.table("blocked_phrases").select("phrase").execute()
        db_phrases = [r["phrase"].lower() for r in res.data]
        if any(phrase in m for phrase in db_phrases):
            return True
    except Exception as e:
        log.warning(f"Blocked phrases DB check failed: {e}")
    return False


def block_user(user_id: str, reason: str = "abusive behaviour"):
    update_user(user_id, {"is_blocked": True, "block_reason": reason})
    log.warning(f"🚫 User {user_id} blocked: {reason}")


# ── Usage tracking ─────────────────────────────────────────────────────────────

def get_daily_usage(user_id: str) -> dict:
    from datetime import date
    today = date.today().isoformat()
    try:
        res = supabase.table("daily_usage").select("*").eq("user_id", user_id).eq("usage_date", today).execute()
        if res.data:
            return res.data[0]
        insert = supabase.table("daily_usage").insert({
            "user_id": user_id,
            "usage_date": today,
            "recipe_suggestions": 0,
            "photo_scans": 0,
            "ai_chef_chats": 0,
        }).execute()
        return insert.data[0] if insert.data else {}
    except Exception as e:
        log.warning(f"Daily usage fetch failed: {e}")
        return {}


def increment_usage(user_id: str, feature: str):
    from datetime import date
    today = date.today().isoformat()
    try:
        usage = get_daily_usage(user_id)
        current = usage.get(feature, 0)
        supabase.table("daily_usage").update({
            feature: current + 1,
        }).eq("user_id", user_id).eq("usage_date", today).execute()
    except Exception as e:
        log.warning(f"Usage increment failed: {e}")


def check_limit(user: dict, feature: str) -> tuple:
    """Returns (allowed: bool, message: str)"""
    from datetime import datetime
    user_id = user["id"]
    lang = user.get("language", "en")
    sw = lang == "sw"

    tier = user.get("tier", "free")
    premium_expires = user.get("premium_expires_at")
    if tier == "premium" and premium_expires:
        try:
            expires = datetime.fromisoformat(premium_expires.replace("Z", "+00:00"))
            if datetime.now(expires.tzinfo) > expires:
                update_user(user_id, {"tier": "free", "premium_expires_at": None})
                tier = "free"
        except Exception:
            pass

    limit = TIER_LIMITS.get(tier, TIER_LIMITS["free"]).get(feature, 999)
    usage = get_daily_usage(user_id)
    current = usage.get(feature, 0)

    if current >= limit:
        if sw:
            msg = (
                f"⚠️ Umefika kikomo chako cha leo cha *{limit}* kwa kipengele hiki.\n\n"
                f"⭐ *Pata Premium kwa {PREMIUM_PRICE}* na upate:\n"
                "• Mapendekezo ya mapishi yasio na kikomo\n"
                "• Uchanganuzi wa picha bila kikomo\n"
                "• Mazungumzo na mpishi bila kikomo\n"
                "• Mpango wa wiki + Muhtasari wa lishe\n\n"
                "Andika *premium* kujua zaidi! 🚀"
            )
        else:
            msg = (
                f"⚠️ You've reached your daily limit of *{limit}* for this feature.\n\n"
                f"⭐ *Upgrade to Premium for {PREMIUM_PRICE}* and get:\n"
                "• Unlimited recipe suggestions\n"
                "• Unlimited photo scanning\n"
                "• Unlimited Chat with Chef\n"
                "• Weekly meal plans + Nutrition summaries\n\n"
                "Reply *premium* to upgrade! 🚀"
            )
        return False, msg
    return True, ""


def is_premium(user: dict) -> bool:
    from datetime import datetime
    if user.get("tier") != "premium":
        return False
    expires = user.get("premium_expires_at")
    if not expires:
        return False
    try:
        exp = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        return datetime.now(exp.tzinfo) <= exp
    except Exception:
        return False


def upgrade_info(lang: str = "en") -> str:
    if lang == "sw":
        return (
            "⭐ *Tunapika Premium*\n\n"
            f"*{PREMIUM_PRICE}* — Lipa kwa M-Pesa\n\n"
            "Unapata nini:\n"
            "✅ Mapendekezo ya mapishi yasio na kikomo\n"
            "✅ Uchanganuzi wa picha bila kikomo\n"
            "✅ Mazungumzo na mpishi bila kikomo\n"
            "✅ Mpango wa chakula wa wiki\n"
            "✅ Muhtasari wa lishe\n"
            "✅ Pantry ya familia\n\n"
            "💳 Andika *lipa* kulipia sasa hivi!\n"
            "_Utapokea ombi la M-Pesa kwenye simu yako._"
        )
    return (
        "⭐ *Tunapika Premium*\n\n"
        f"*{PREMIUM_PRICE}* — paid via M-Pesa\n\n"
        "What you get:\n"
        "✅ Unlimited recipe suggestions\n"
        "✅ Unlimited photo scanning\n"
        "✅ Unlimited Chat with Chef\n"
        "✅ Weekly meal plans\n"
        "✅ Nutrition summaries\n"
        "✅ Family shared pantry\n\n"
        "💳 Type *pay* to subscribe now!\n"
        "_You'll get an M-Pesa prompt on your phone._"
    )


# ── Onboarding ─────────────────────────────────────────────────────────────────

def handle_onboarding(user: dict, msg: str) -> tuple[str, bool]:
    step = user.get("onboarding_step", 0)
    user_id = user["id"]
    lang = user.get("language", "en")
    sw = lang == "sw"

    if step == 0:
        update_user(user_id, {"onboarding_step": 1})
        return (
            "👋 Welcome to *Tunapika*! 🍳\n"
            "I help you cook great meals from what you already have.\n\n"
            "First, choose your preferred language:\n\n"
            "1️⃣  🇬🇧 *English*\n"
            "2️⃣  🇰🇪 *Kiswahili*\n\n"
            "Reply *1* or *2*", False
        )

    if step == 1:
        lang = "sw" if msg.strip() in ("2", "kiswahili", "swahili") else "en"
        update_user(user_id, {"language": lang, "onboarding_step": 2})
        if lang == "sw":
            return (
                "Sawa! 🇰🇪\n\n"
                "👋 Habari! Mimi ni *Tunapika* — msaidizi wako wa kupika! 🍳\n\n"
                "Nitakusaidia kuamua unapike nini kulingana na vitu vilivyo kwenye "
                "jokofu na pantry yako.\n\n"
                "Nikuite jina gani? 😊", False
            )
        return (
            "Great! 🇬🇧\n\n"
            "👋 Hi! *Tunapika* here — your personal AI kitchen assistant! 🍳\n\n"
            "I'll help you decide what to cook based on what's in your fridge and pantry.\n\n"
            "What shall I call you? 😊", False
        )

    if step == 2:
        name = msg.strip().title()
        lang = user.get("language", "en")
        sw = lang == "sw"
        update_user(user_id, {"full_name": name, "onboarding_step": 3})
        if sw:
            return (
                f"Karibu, *{name}*! 😊\n\n"
                "Kabla hatujaanza, tafadhali soma kanusho hili:\n\n"
                "⚠️ *Kanusho*\n"
                "_Tunapika ni msaidizi wa AI na si badala ya ushauri wa kitaalamu "
                "wa lishe au matibabu. Daima shauriana na daktari au mtaalamu wa "
                "lishe kwa mahitaji maalum ya kiafya._\n\n"
                "Je, unakubali Masharti na Vigezo vyetu?\n"
                "📄 _https://claude.ai/artifact/BQxxnyoAVXfEM28xbFL18o_\n\n"
                "1️⃣ Ndiyo, nakubali ✅\n"
                "2️⃣ Hapana, toka ❌", False
            )
        return (
            f"Nice to meet you, *{name}*! 😊\n\n"
            "Before we get started, please read our disclaimer:\n\n"
            "⚠️ *Disclaimer*\n"
            "_Tunapika is an AI assistant and is not a substitute for professional "
            "nutritional or medical advice. Always consult a qualified nutritionist "
            "or doctor for health-specific dietary needs._\n\n"
            "Do you accept our Terms & Conditions?\n"
            "📄 _https://claude.ai/artifact/BQxxnyoAVXfEM28xbFL18o_\n\n"
            "1️⃣ Yes, I accept ✅\n"
            "2️⃣ No, exit ❌", False
        )

    if step == 3:
        lang = user.get("language", "en")
        sw = lang == "sw"
        m_lower = msg.strip().lower()
        if m_lower in ("1", "yes", "i accept", "ndiyo", "nakubali", "yes i accept", "accept"):
            update_user(user_id, {"onboarding_step": 4})
            if sw:
                return ("✅ Asante! Sasa tuanze.\n\nUna *mzio wowote wa chakula?*\n\nMf. _karanga, maziwa, gluteni, nguruwe_\nAu andika *hapana*.", False)
            return ("✅ Great, let's get started!\n\nDo you have any *food allergies or dietary restrictions?*\n\ne.g. _nuts, dairy, gluten, pork_\nOr type *none*.", False)
        else:
            if sw:
                return ("Sawa, hakuna shida! Rudi wakati wowote uko tayari. Kwa heri! 👋", False)
            return ("No problem! Come back whenever you're ready. Goodbye! 👋", False)

    if step == 4:
        allergies = [] if msg.strip().lower() in ("none", "hapana") else [a.strip() for a in msg.replace(",", " ").split() if a.strip()]
        update_user(user_id, {"allergies": allergies, "onboarding_step": 5})
        ack = ("Mzio wako umeandikwa! ✅" if allergies else "Sawa, huna mzio! ✅") if sw else ("Noted your allergies! ✅" if allergies else "Great, no allergies! ✅")
        if sw:
            return (f"{ack}\n\nUnapenda *vyakula au milo gani?* 🥰\n\nMf. _pilau, kuku, pasta, ugali_\nAu andika *ruka*.", False)
        return (f"{ack}\n\nWhat are some *meals or foods you love?* 🥰\n\ne.g. _pilau, chicken, pasta, ugali_\nOr type *skip*.", False)

    if step == 5:
        liked = [] if msg.strip().lower() in ("skip", "ruka") else [a.strip() for a in msg.replace(",", " ").split() if a.strip()]
        update_user(user_id, {"liked_meals": liked, "onboarding_step": 6})
        if sw:
            return ("Vizuri! 😄\n\nKuna *vyakula unavyoepuka?*\n\nMf. _samaki, ini_\nAu andika *hapana*.", False)
        return ("Yum! Great taste 😄\n\nAny *foods or meals you dislike or avoid?*\n\ne.g. _fish, liver_\nOr type *none*.", False)

    if step == 6:
        disliked = [] if msg.strip().lower() in ("none", "hapana") else [a.strip() for a in msg.replace(",", " ").split() if a.strip()]
        update_user(user_id, {"disliked_meals": disliked, "onboarding_step": 7})
        if sw:
            return ("Sawa! 🙅\n\n*Bajeti yako ya chakula kwa wiki?*\n\n1️⃣ *chini* — Chini ya Ksh 1,000\n2️⃣ *kati* — Ksh 1,000–3,000\n3️⃣ *juu* — Ksh 3,000+\n\nJibu *chini*, *kati*, au *juu*.", False)
        return ("Noted! 🙅\n\n*What's your weekly food budget?*\n\n1️⃣ *low* — Under Ksh 1,000\n2️⃣ *medium* — Ksh 1,000–3,000\n3️⃣ *high* — Ksh 3,000+\n\nReply *low*, *medium*, or *high*.", False)

    if step == 7:
        budget = msg.strip().lower()
        if budget not in ("low", "medium", "high"):
            return ("Please reply with *low*, *medium*, or *high* 😊", False)
        update_user(user_id, {"budget": budget, "onboarding_step": 8})
        cuisine_list = "\n".join([f"{i+1}️⃣ {c}" for i, c in enumerate(CUISINES)])
        return (
            "Got it! 💰\n\n"
            "Would you like to *explore other cuisines* beyond Kenyan food? 🌍\n\n"
            f"{cuisine_list}\n\n"
            "Reply with the *numbers* of cuisines you'd like (e.g. _1, 3_)\n"
            "Or type *no* to stick to Kenyan food only.", False
        )

    if step == 8:
        m = msg.strip().lower()
        if m == "no":
            update_user(user_id, {"open_to_cuisines": False, "preferred_cuisines": ["Kenyan"], "onboarding_step": 9})
        else:
            selected = []
            for part in m.replace(",", " ").split():
                try:
                    idx = int(part.strip()) - 1
                    if 0 <= idx < len(CUISINES):
                        selected.append(CUISINES[idx])
                except ValueError:
                    for c in CUISINES:
                        if part in c.lower():
                            selected.append(c)
            if not selected:
                selected = ["Kenyan"]
            update_user(user_id, {"open_to_cuisines": True, "preferred_cuisines": selected, "onboarding_step": 9})
        return (
            "Awesome! 🌍\n\n"
            "How do you prefer to cook?\n\n"
            "1️⃣ *daily* — I cook fresh every day\n"
            "2️⃣ *meal prep* — I prep meals once a week\n\n"
            "Reply *daily* or *meal prep*.", False
        )

    if step == 9:
        m = msg.strip().lower()
        style = "meal_prep" if "meal" in m or "prep" in m or m == "2" else "daily"
        update_user(user_id, {"cooking_style": style, "onboarding_step": 10})
        if sw:
            return ("Vizuri! 🍳\n\nUna watu wangapi nyumbani wanaokula pamoja?\n\ne.g. _1, 2, 4_\nAu andika *ruka*.", False)
        return ("Got it! 🍳\n\nHow many people do you cook for at home?\n\ne.g. _1, 2, 4_\nOr type *skip*.", False)

    if step == 10:
        m = msg.strip().lower()
        household_size = None
        if m not in ("skip", "ruka"):
            try:
                household_size = int(m.split()[0])
            except Exception:
                pass
        update_user(user_id, {"household_size": household_size, "onboarding_step": 11})
        if sw:
            return ("Sawa! 👨‍👩‍👧\n\nUnaishi wapi? (Mji au kaunti)\n\nMf. _Nairobi, Mombasa, Kisumu_\nAu andika *ruka*.", False)
        return ("Got it! 👨‍👩‍👧\n\nWhich city or region are you in?\n\ne.g. _Nairobi, Mombasa, Kisumu, London_\nOr type *skip*.", False)

    if step == 11:
        m = msg.strip()
        region = None if m.lower() in ("skip", "ruka") else m.title()
        update_user(user_id, {"region": region, "onboarding_step": 12})
        if sw:
            return ("📍 Sawa!\n\nUna ujuzi gani wa kupika?\n\n1️⃣ *Mwanzo* — Ninajifunza\n2️⃣ *Kati* — Najua mambo ya msingi\n3️⃣ *Uzoefu* — Napika vizuri\n\nJibu *1*, *2* au *3*.", False)
        return ("📍 Got it!\n\nHow would you rate your cooking skills?\n\n1️⃣ *Beginner* — Still learning\n2️⃣ *Intermediate* — Know the basics\n3️⃣ *Advanced* — Confident cook\n\nReply *1*, *2* or *3*.", False)

    if step == 12:
        m = msg.strip().lower()
        skill_map = {"1": "beginner", "beginner": "beginner", "mwanzo": "beginner",
                     "2": "intermediate", "intermediate": "intermediate", "kati": "intermediate",
                     "3": "advanced", "advanced": "advanced", "uzoefu": "advanced"}
        skill = skill_map.get(m, "intermediate")
        update_user(user_id, {"cooking_skill": skill, "onboarding_step": 13})
        if sw:
            return ("👨‍🍳 Vizuri!\n\nUnapenda chakula chenye kiwango gani cha utiaji?\n\n1️⃣ *Kidogo* — Sipendi pilipili\n2️⃣ *Wastani* — Kidogo kidogo\n3️⃣ *Ukali* — Napenda moto\n4️⃣ *Ukali sana* — Kadri iwezekanavyo!\n\nJibu *1*–*4*.", False)
        return ("👨‍🍳 Great!\n\nHow much spice do you like in your food?\n\n1️⃣ *Mild* — No heat please\n2️⃣ *Medium* — A little warmth\n3️⃣ *Hot* — I like it spicy\n4️⃣ *Very hot* — The hotter the better!\n\nReply *1*–*4*.", False)

    if step == 13:
        m = msg.strip().lower()
        spice_map = {"1": "mild", "mild": "mild", "kidogo": "mild",
                     "2": "medium", "medium": "medium", "wastani": "medium",
                     "3": "hot", "hot": "hot", "ukali": "hot",
                     "4": "very hot", "very hot": "very hot", "ukali sana": "very hot"}
        spice = spice_map.get(m, "medium")
        update_user(user_id, {"spice_tolerance": spice, "onboarding_step": 14})
        if sw:
            return ("🌶️ Sawa!\n\nUna malengo gani ya kiafya? (Chagua moja au zaidi)\n\n1️⃣ Kupunguza uzito\n2️⃣ Kuongeza misuli\n3️⃣ Chakula bora na uwiano\n4️⃣ Udhibiti wa ugonjwa (kisukari, shinikizo la damu n.k)\n5️⃣ Hakuna — Napenda tu kula vizuri\n\nJibu kwa nambari e.g. _1, 3_ au *ruka*.", False)
        return ("🌶️ Perfect!\n\nDo you have any health goals? (Choose one or more)\n\n1️⃣ Weight loss\n2️⃣ Muscle gain\n3️⃣ Balanced / healthy eating\n4️⃣ Managing a condition (diabetes, hypertension etc.)\n5️⃣ None — I just want to eat well\n\nReply with numbers e.g. _1, 3_ or *skip*.", False)

    if step == 14:
        m = msg.strip().lower()
        goal_map = {
            "1": "weight_loss", "2": "muscle_gain", "3": "balanced",
            "4": "medical", "5": "none",
            "weight loss": "weight_loss", "muscle gain": "muscle_gain",
            "balanced": "balanced", "medical": "medical", "none": "none",
            "kupunguza uzito": "weight_loss", "kuongeza misuli": "muscle_gain",
            "chakula bora": "balanced", "ugonjwa": "medical", "hakuna": "none",
        }
        health_goals = []
        if m not in ("skip", "ruka", "5", "none", "hakuna"):
            for part in m.replace(",", " ").split():
                g = goal_map.get(part.strip())
                if g and g != "none":
                    health_goals.append(g)
        update_user(user_id, {"health_goals": health_goals or [], "onboarding_step": 15})
        if sw:
            return ("💪 Vizuri!\n\nSwali la mwisho kabisa — na ni la hiari:\n\nMshahara wako huja lini kwa kawaida? Hii inakusaidia kupata mapendekezo ya chakula cha bei nafuu mwishoni mwa mwezi.\n\ne.g. _25_ au _1_\nAu andika *ruka* — sawa kabisa!", False)
        return ("💪 Almost done!\n\nOne last question — completely optional:\n\nWhat day of the month does your salary usually arrive? This helps me suggest budget-friendly meals when funds are low.\n\ne.g. _25_ or _1_\nOr type *skip* — totally fine!", False)

    if step == 15:
        m = msg.strip().lower()
        payday = None
        if m not in ("skip", "ruka"):
            try:
                payday = int(m.split()[0])
                if not 1 <= payday <= 31:
                    payday = None
            except Exception:
                pass
        update_user(user_id, {"payday": payday, "onboarding_step": 16})
        if sw:
            return (
                "🍳 Sawa! Swali moja zaidi — unatumia nini kupikia?\n\n"
                "1️⃣ Jiko la gesi\n"
                "2️⃣ Jiko la umeme\n"
                "3️⃣ Jiko la mkaa (charcoal)\n"
                "4️⃣ Mseto — zaidi ya moja\n\n"
                "Jibu *1*, *2*, *3* au *4*.", False
            )
        return (
            "🍳 Almost there! One more question — what do you cook on?\n\n"
            "1️⃣ Gas burner\n"
            "2️⃣ Electric stove\n"
            "3️⃣ Jiko (charcoal)\n"
            "4️⃣ Mix of these\n\n"
            "Reply *1*, *2*, *3* or *4*.", False
        )

    if step == 16:
        m = msg.strip().lower()
        method_map = {
            "1": "gas", "gas": "gas", "gesi": "gas",
            "2": "electric", "electric": "electric", "umeme": "electric",
            "3": "jiko", "jiko": "jiko", "charcoal": "jiko", "mkaa": "jiko",
            "4": "mixed", "mix": "mixed", "mseto": "mixed",
        }
        method = method_map.get(m, "gas")
        update_user(user_id, {"cooking_method": method, "onboarding_step": 17})
        if sw:
            return (
                "👍 Sawa!\n\n"
                "Je, una vifaa gani hivi? (Jibu kwa nambari, e.g. _1 3_)\n\n"
                "1️⃣ Friji / Freezer\n"
                "2️⃣ Oveni\n"
                "3️⃣ Blender\n"
                "4️⃣ Microwave\n"
                "5️⃣ Air fryer\n"
                "6️⃣ Sufuria ya shinikizo (pressure cooker)\n"
                "7️⃣ Kupikia kwa mkaa nje (outdoor jiko)\n\n"
                "_Au andika *hapana* kama huna vitu hivi._", False
            )
        return (
            "👍 Got it!\n\n"
            "Which of these do you have at home? (Reply with numbers, e.g. _1 3_)\n\n"
            "1️⃣ Fridge / Freezer\n"
            "2️⃣ Oven\n"
            "3️⃣ Blender\n"
            "4️⃣ Microwave\n"
            "5️⃣ Air fryer\n"
            "6️⃣ Pressure cooker\n"
            "7️⃣ Outdoor jiko / charcoal grill\n\n"
            "_Or type *none* if you don't have any of these._", False
        )

    if step == 17:
        m_raw = msg.strip().lower()
        appliance_map = {
            "1": "freezer", "2": "oven", "3": "blender",
            "4": "microwave", "5": "air_fryer", "6": "pressure_cooker",
            "7": "outdoor_jiko",
        }
        appliances = []
        if m_raw not in ("none", "hapana"):
            for part in m_raw.replace(",", " ").split():
                a = appliance_map.get(part.strip())
                if a:
                    appliances.append(a)
        update_user(user_id, {"appliances": appliances, "onboarding_step": 18})
        if sw:
            return (
                "👍 Vizuri!\n\n"
                "Je, unapika vipi kwa kawaida? 🍳\n\n"
                "1️⃣ *Napika mara moja kwa wiki* — Napanga chakula cha wiki nzima siku moja\n"
                "2️⃣ *Nina menyu / ratiba* — Ninapanga nini nitapika kila siku, halafu napika kila siku\n"
                "3️⃣ *Naamua kila siku* — Naamua ninachopika asubuhi au jioni", False
            )
        return (
            "👍 Got it!\n\n"
            "How do you usually cook? 🍳\n\n"
            "1️⃣ *I cook once for the whole week* — batch cook everything on one day\n"
            "2️⃣ *I plan a weekly menu* — I plan what to cook each day but cook fresh daily\n"
            "3️⃣ *I decide each day* — I figure out what to cook on the day", False
        )

    if step == 18:
        m_raw = msg.strip().lower()
        style_map = {
            "1": "batch", "batch": "batch", "cook once": "batch", "napika mara moja": "batch",
            "2": "menu", "menu": "menu", "nina menyu": "menu", "ratiba": "menu",
            "3": "daily", "daily": "daily", "naamua": "daily", "each day": "daily",
        }
        cooking_style = style_map.get(m_raw, "daily")
        update_user(user_id, {"cooking_style": cooking_style, "onboarding_step": 19})
        if sw:
            return (
                "👍 Sawa!\n\n"
                "Unapika mlo gani nyumbani? (Chagua moja au zaidi, e.g. _1 3_)\n\n"
                "1️⃣ 🌅 *Kiamsha kinywa* — Breakfast\n"
                "2️⃣ ☀️ *Chakula cha mchana* — Lunch\n"
                "3️⃣ 🌙 *Chakula cha jioni* — Dinner", False
            )
        return (
            "👍 Got it!\n\n"
            "Which meals do you cook at home? (Pick one or more, e.g. _1 3_)\n\n"
            "1️⃣ 🌅 *Breakfast*\n"
            "2️⃣ ☀️ *Lunch*\n"
            "3️⃣ 🌙 *Dinner*", False
        )

    if step == 19:
        m_raw = msg.strip().lower()
        meal_map = {"1": "breakfast", "2": "lunch", "3": "dinner"}
        planned_meals = []
        for part in m_raw.replace(",", " ").split():
            meal = meal_map.get(part.strip())
            if meal:
                planned_meals.append(meal)
        if not planned_meals:
            planned_meals = ["dinner"]  # sensible default
        update_user(user_id, {"planned_meals": planned_meals, "onboarding_step": 20})
        # Ask for dinner nudge time (everyone gets this)
        if sw:
            return (
                "👍 Vizuri!\n\n"
                "Unataka kupokea ukumbusho wa chakula cha jioni saa ngapi? ⏰\n\n"
                "1️⃣ Saa 10 asubuhi (4pm)\n"
                "2️⃣ Saa 11 asubuhi (5pm) — kawaida\n"
                "3️⃣ Saa 12 jioni (6pm)\n\n"
                "_Au andika wakati wako, e.g. *3:30pm*_", False
            )
        return (
            "👍 Perfect!\n\n"
            "What time should I nudge you about dinner? ⏰\n\n"
            "1️⃣ 4pm\n"
            "2️⃣ 5pm — most popular\n"
            "3️⃣ 6pm\n\n"
            "_Or type your own time, e.g. *4:30pm*_", False
        )

    if step == 20:
        m_raw = msg.strip().lower()
        # Parse nudge hour
        hour_map = {"1": 16, "2": 17, "3": 18}
        nudge_hour = hour_map.get(m_raw.strip())
        if nudge_hour is None:
            # Try to parse a time like "4:30pm", "5pm", "17:00"
            t_match = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", m_raw)
            if t_match:
                h = int(t_match.group(1))
                meridiem = t_match.group(3)
                if meridiem == "pm" and h < 12:
                    h += 12
                elif meridiem == "am" and h == 12:
                    h = 0
                nudge_hour = max(6, min(22, h))
            else:
                nudge_hour = 17  # fallback
        name = user.get("full_name", "Friend")
        cooking_style = user.get("cooking_style", "daily")
        planned_meals = user.get("planned_meals") or ["dinner"]
        breakfast_nudge = "breakfast" in planned_meals and cooking_style == "daily"
        update_user(user_id, {
            "dinner_nudge_hour": nudge_hour,
            "breakfast_nudge_enabled": breakfast_nudge,
            "lunch_nudge_enabled": "lunch" in planned_meals and cooking_style == "daily",
            "onboarding_complete": True,
            "onboarding_step": 21,
            "awaiting_meal_type": False,
            "awaiting_pantry_action": False,
            "awaiting_profile_action": False,
            "awaiting_cooking_confirmation": False,
            "pending_recipe_options": None,
        })
        # Set up notification prefs rows
        try:
            supabase.table("user_notification_prefs").upsert([
                {
                    "user_id": user_id, "notif_type": "daily_dinner",
                    "enabled": True, "hour_of_day": nudge_hour,
                },
            ] + ([{
                "user_id": user_id, "notif_type": "daily_breakfast",
                "enabled": True, "hour_of_day": 6,
            }] if breakfast_nudge else []),
            on_conflict="user_id,notif_type").execute()
        except Exception as e:
            log.warning(f"Could not set notification prefs: {e}")

        nudge_time = f"{nudge_hour % 12 or 12}{'am' if nudge_hour < 12 else 'pm'}"
        style_msgs = {
            "batch": "I'll help you plan your whole week in one go! 📅",
            "menu":  "I'll send you your planned dinner each evening so you're ready! 📋",
            "daily": f"I'll ask what you're in the mood for at {nudge_time} each day! 🍳",
        }
        style_msg = style_msgs.get(cooking_style, style_msgs["daily"])
        if sw:
            return (
                f"🎉 Umeweka vizuri kabisa, *{name}*! Karibu PantryChef! 🧑‍🍳\n\n"
                f"{style_msg}\n\n"
                "Sasa niambie una nini nyumbani sasa hivi:\n\n"
                "💬 _\"Nina mayai, nyanya, mchele na kuku\"_\n"
                "💬 _\"Nimenunua unga, vitunguu na nyama\"_\n\n"
                "📸 Au piga picha ya friji au risiti yako!\n\n"
                "_Andika *ruka* kama unataka kufanya hivi baadaye_", True
            )
        return (
            f"🎉 You're all set, *{name}*! Welcome to PantryChef! 🧑‍🍳\n\n"
            f"{style_msg}\n\n"
            "Now tell me what you have at home right now:\n\n"
            "💬 _\"I have eggs, tomatoes, rice and chicken\"_\n"
            "💬 _\"I bought flour, onions and minced beef\"_\n\n"
            "📸 Or send a photo of your fridge or receipt!\n\n"
            "_Type *skip* to do this later_", True
        )

    return (HELP_MSG, True)


# ── Conversation helpers ──────────────────────────────────────────────────────

def conversation_closer(name: str, lang: str = "en", prefix: str = "") -> str:
    """Warm conversation ender — shown after rating or 'not yet'."""
    prefix_block = (prefix + "\n\n") if prefix else ""
    if lang == "sw":
        closer = (
            f"{prefix_block}"
            f"Hiyo inatosha kwa sasa, *{name}*! 🍳\n"
            "Rudi unapohisi njaa tena 😊\n\n"
            "_Andika *hi* wakati wowote_ 👋"
        )
    else:
        closer = (
            f"{prefix_block}"
            f"That's it from me for now, *{name}*! 🍳\n"
            "Come back when you're hungry again 😊\n\n"
            "_Reply *hi* anytime_ 👋"
        )
    return closer


def handle_reentry(user: dict, msg: str) -> str:
    """
    Smart re-entry handler — detects where the user left off and
    resumes or greets accordingly.
    """
    name = user.get("full_name", "Friend")
    lang = user.get("language", "en")
    sw = lang == "sw"

    # ── Mid-onboarding: dropped off during setup ──────────────────────────────
    if not user.get("onboarding_complete"):
        step = user.get("onboarding_step", 0)
        if step > 0:
            if sw:
                return (
                    f"Karibu tena, *{name}*! 👋\n\n"
                    f"Tulikuwa tukiendelea na usanidi wako (hatua {step}/15).\n"
                    "Tuendelee? Jibu chochote kuendelea."
                )
            return (
                f"Welcome back, *{name}*! 👋\n\n"
                f"We were in the middle of your setup (step {step}/15).\n"
                "Just reply anything to continue where you left off."
            )
        # Brand new — let onboarding handle it
        return None  # caller falls through to normal onboarding

    # ── Mid-cooking flow: was shown recipes but never picked one ─────────────
    pending_options = user.get("pending_recipe_options")
    if pending_options:
        try:
            import json as _json
            option_ids = _json.loads(pending_options)
            if option_ids:
                if sw:
                    return (
                        f"Karibu tena, *{name}*! 👋\n\n"
                        "Inaonekana uliondoka ukiwa na mapishi fulani uliyopewa — \n"
                        "bado unaweza kuchagua nambari, au andika *cook* kuanza upya."
                    )
                return (
                    f"Welcome back, *{name}*! 👋\n\n"
                    "Looks like you left with some recipe options on the table — \n"
                    "you can still pick a number, or type *cook* to start fresh."
                )
        except Exception:
            pass

    # ── Mid-confirmation: got a recipe, never confirmed if they cooked it ─────
    if user.get("awaiting_cooking_confirmation"):
        recipe_name = user.get("last_suggested_recipe_name", "your recipe")
        if sw:
            return (
                f"Karibu tena, *{name}*! 👋\n\n"
                f"Je, ulimaliza kupika *{recipe_name}*?\n\n"
                "1️⃣  ✅ *Ndiyo, nilipika*\n"
                "2️⃣  🥕 *Nilitumia baadhi ya viungo*\n"
                "3️⃣  ❌ *Bado sijakipika*"
            )
        return (
            f"Welcome back, *{name}*! 👋\n\n"
            f"Did you ever get around to cooking *{recipe_name}*?\n\n"
            "1️⃣  ✅ *Yes, I cooked it*\n"
            "2️⃣  🥕 *Used some ingredients*\n"
            "3️⃣  ❌ *Never got around to it*"
        )

    # ── Normal return: completed user, no pending state ───────────────────────
    last_recipe = user.get("last_suggested_recipe_name")

    # Time-aware greeting
    from datetime import datetime
    import pytz
    try:
        tz = pytz.timezone("Africa/Nairobi")
        hour = datetime.now(tz).hour
    except Exception:
        hour = 12  # fallback if pytz not available

    if hour < 12:
        time_emoji = "🌅"
        time_greeting = "Habari za asubuhi" if sw else "Good morning"
    elif hour < 17:
        time_emoji = "☀️"
        time_greeting = "Habari za mchana" if sw else "Good afternoon"
    else:
        time_emoji = "🌙"
        time_greeting = "Habari za jioni" if sw else "Good evening"

    if last_recipe and sw:
        opener = (
            f"{time_emoji} {time_greeting}, *{name}*! 👋\n\n"
            f"Mara ya mwisho ulikuwa ukipika *{last_recipe}* — "
            f"ilikuwa ladha? 😄\n\n"
        )
    elif last_recipe:
        opener = (
            f"{time_emoji} {time_greeting}, *{name}*! 👋\n\n"
            f"Last time you were making *{last_recipe}* — "
            f"hope it turned out great! 😄\n\n"
        )
    else:
        if sw:
            opener = f"{time_emoji} {time_greeting}, *{name}*! 👋\n\nTunapika nini leo?\n\n"
        else:
            opener = f"{time_emoji} {time_greeting}, *{name}*! 👋\n\nWhat are we cooking today?\n\n"

    return opener + main_menu(name, lang)


# ── Intent router ──────────────────────────────────────────────────────────────

RECIPE_KEYWORDS = ["cook", "recipe", "hungry", "what are we", "breakfast", "lunch",
                   "dinner", "meal prep", "weekly plan", "supper",
                   "morning", "evening", "brunch", "snack"]
EXPLICIT_COMMANDS = ["help", "menu", "start", "hi", "hello", "hey", "pantry",
                     "ingredients", "saved", "favourites", "favorites", "profile",
                     "my profile", "settings", "edit profile", "update profile"]


def looks_like_pantry_message(msg: str) -> bool:
    m = msg.lower()
    pantry_signals = [
        "i have", "i've got", "i got", "i bought", "just bought", "just got",
        "we have", "at home", "in my fridge", "in the fridge", "in my kitchen",
        "i picked up", "picked up some", "i found", "there's some", "got some",
        "went shopping", "from the shop", "from the market", "nimenunua", "niko na",
        "nimepata", "niko nazo", "kuna", "nimebuy",
        "i used", "i finished", "ran out", "used up", "no more", "finished the",
        "i don't have", "i do not have", "out of", "imekwisha", "nimemaliza",
        "hakuna", "nimetumia", "imeisha",
    ]
    return any(signal in m for signal in pantry_signals)


def route(msg: str, user: dict) -> str:
    user_id = user["id"]
    m = msg.strip().lower()
    name = user.get("full_name", "Friend")
    lang = user.get("language", "en")
    meal_type = None

    COOK_CONFIRM_TRIGGERS = {"yes, i cooked it", "yes i cooked it", "yes", "1", "cooked", "i cooked it", "ndiyo", "nimepika"}
    COOK_DENY_TRIGGERS = {"no", "not yet", "3", "hapana", "bado"}
    COOK_SOME_TRIGGERS = {"used some", "used some ingredients", "2", "some", "baadhi"}

    # COOKING CONFIRMATION
    if user.get("awaiting_cooking_confirmation"):
        recipe_name = user.get("last_suggested_recipe_name", "that recipe")
        recipe_id = user.get("last_suggested_recipe_id")
        if m in COOK_CONFIRM_TRIGGERS:
            update_user(user_id, {"awaiting_cooking_confirmation": False})
            if recipe_id:
                res = supabase.table("recipe_ingredients").select("ingredients(name)").eq("recipe_id", recipe_id).execute()
                ing_names = [r["ingredients"]["name"] for r in res.data if r.get("ingredients")]
                removed, _ = remove_ingredients(user_id, ing_names)
                update_user(user_id, {
                    "awaiting_rating_recipe_id": str(recipe_id),
                    "awaiting_rating_recipe_name": recipe_name,
                })
                lines = [f"✅ Great cook, {name}! Removed from your pantry:"]
                lines += [f"  • {i}" for i in removed]
                lines += [
                    "",
                    f"⭐ How was *{recipe_name}*? Rate it:",
                    "1️⃣ ⭐ Didn't like it",
                    "2️⃣ ⭐⭐ It was okay",
                    "3️⃣ ⭐⭐⭐ Pretty good!",
                    "4️⃣ ⭐⭐⭐⭐ Really enjoyed it",
                    "5️⃣ ⭐⭐⭐⭐⭐ Absolutely loved it!",
                    "",
                    "_Or reply *skip* to skip the rating_"
                ]
                return "\n".join(lines)
        elif m in COOK_SOME_TRIGGERS:
            update_user(user_id, {"awaiting_cooking_confirmation": False})
            return t("used_some", lang)
        elif m in COOK_DENY_TRIGGERS:
            update_user(user_id, {"awaiting_cooking_confirmation": False})
            return conversation_closer(name, lang, prefix="👍 No problem! Your pantry is saved.")
        else:
            return (
                f"Did you end up cooking *{recipe_name}*? 👨‍🍳\n\n"
                "1️⃣  ✅ *Yes, I cooked it* — remove ingredients from pantry\n"
                "2️⃣  🥕 *Used some ingredients* — tell me which ones\n"
                "3️⃣  ❌ *Not yet* — keep pantry as is"
            )

    # NEW APPLIANCE — "I bought an airfryer" / "nimepata oven" / "I have a blender now"
    _new_appliance = re.search(
        r"(?:i (?:bought|got|have|purchased|just got)|nimepata|nimenunua|nina sasa)\s+a?n?\s*"
        r"(air\s*fry(?:er)?|oven|blender|freezer|microwave|pressure\s*cooker|jiko)",
        m, re.IGNORECASE,
    )
    if _new_appliance:
        raw = _new_appliance.group(1).lower().replace(" ", "_").replace("-", "_")
        # Normalise to our canonical keys
        APPLIANCE_CANON = {
            "air_fryer": "air_fryer", "airfryer": "air_fryer", "air_fry": "air_fryer",
            "oven": "oven", "blender": "blender", "freezer": "freezer",
            "microwave": "microwave",
            "pressure_cooker": "pressure_cooker", "jiko": "outdoor_jiko",
        }
        canon = APPLIANCE_CANON.get(raw, raw)
        current = list(user.get("appliances") or [])
        if canon not in current:
            current.append(canon)
            update_user(user_id, {"appliances": current})
        appliance_labels = {
            "air_fryer": "air fryer", "oven": "oven", "blender": "blender",
            "freezer": "freezer", "microwave": "microwave",
            "pressure_cooker": "pressure cooker", "outdoor_jiko": "outdoor jiko",
        }
        label = appliance_labels.get(canon, canon.replace("_", " "))
        if lang == "sw":
            return (f"🎉 Vizuri! Nimeongeza *{label}* kwenye vifaa vyako vya jikoni.\n\n"
                    f"Mapishi yanayohitaji {label} yataonekana sasa unapoomba mapishi. 🍳")
        return (f"🎉 Nice! I've added *{label}* to your kitchen equipment.\n\n"
                f"Recipes that use a {label} will now show up when you ask for suggestions. 🍳")

    # SAVE RECIPE HANDLER
    SAVE_TRIGGERS = {"save", "hifadhi", "save recipe", "hifadhi mapishi", "yes save", "save it"}
    if m in SAVE_TRIGGERS:
        title = user.get("last_recipe_title", "")
        recipe_text = user.get("last_recipe_text", "")
        if title and recipe_text:
            return save_recipe_for_user(
                user_id, title, recipe_text,
                meal_type=user.get("last_recipe_meal_type"),
                cuisine=user.get("last_recipe_cuisine"),
                user=user,
            )
        return ("No recent recipe to save. Get a recipe first by typing *cook*."
                if lang == "en" else
                "Hakuna mapishi ya hivi karibuni. Pata mapishi kwanza kwa kuandika *cook*.")

    # RATING HANDLER
    if user.get("awaiting_rating_recipe_id") and (m in ("1","2","3","4","5") or m == "skip"):
        recipe_id = user.get("awaiting_rating_recipe_id")
        recipe_name = user.get("awaiting_rating_recipe_name", "that recipe")
        update_user(user_id, {"awaiting_rating_recipe_id": None, "awaiting_rating_recipe_name": None})
        if m != "skip" and m in ("1","2","3","4","5"):
            rating = int(m)
            stars = "⭐" * rating
            try:
                supabase.table("recipe_ratings").upsert({
                    "user_id": user_id,
                    "recipe_id": recipe_id,
                    "rating": rating,
                }).execute()
                avg_res = supabase.table("recipe_ratings").select("rating").eq("recipe_id", recipe_id).execute()
                if avg_res.data:
                    ratings = [r["rating"] for r in avg_res.data]
                    avg = round(sum(ratings) / len(ratings), 2)
                    supabase.table("recipes").update({
                        "avg_rating": avg,
                        "rating_count": len(ratings)
                    }).eq("id", recipe_id).execute()
            except Exception as e:
                log.warning(f"Rating save failed: {e}")
            messages = {
                1: f"Thanks for the feedback! We'll try to suggest better next time 🙏",
                2: f"Thanks! We'll keep improving the suggestions 👍",
                3: f"Glad it was decent! {stars}",
                4: f"Great to hear you enjoyed it! {stars} 🎉",
                5: f"Amazing! So glad you loved *{recipe_name}*! {stars} 🎉🎉",
            }
            return messages.get(rating, "Thanks for rating!") + "\n\n" + conversation_closer(name, lang)
        return "No worries! " + conversation_closer(name, lang)

    # RECIPE SELECTION
    pending_options = user.get("pending_recipe_options")
    if pending_options and m.strip() in ("1", "2", "3", "4", "5"):
        try:
            option_ids = json.loads(pending_options)
            idx = int(m.strip()) - 1
            if 0 <= idx < len(option_ids):
                recipe_id = option_ids[idx]
                res = supabase.table("recipes").select(
                    "id, name, description, instructions, cuisine, meal_type, "
                    "prep_time_minutes, cook_time_minutes, servings, difficulty, "
                    "calories_per_serving, protein_g, carbs_g, fat_g, is_ai_generated, "
                    "avg_rating, rating_count, "
                    "recipe_ingredients(ingredients(name))"
                ).eq("id", recipe_id).execute()
                if res.data:
                    recipe = res.data[0]
                    update_user(user_id, {"pending_recipe_options": None})
                    pantry = get_pantry_names(user_id)
                    all_ings = [
                        ri["ingredients"]["name"]
                        for ri in recipe.get("recipe_ingredients", [])
                        if ri.get("ingredients") and ri["ingredients"].get("name")
                    ]
                    missing = [i for i in all_ings if i.lower() not in pantry]
                    try:
                        supabase.table("user_recipe_suggestions").insert({
                            "user_id": user_id, "recipe_id": recipe["id"]
                        }).execute()
                    except Exception:
                        pass
                    return format_recipe_with_followup(recipe, user_id, missing=missing, lang=lang)
        except Exception as e:
            log.warning(f"Recipe selection error: {e}")
        update_user(user_id, {"pending_recipe_options": None})

    # CHEF CHAT HANDLER
    if user.get("awaiting_chef_chat") or any(p in m for p in [
        "vegan", "vegetarian", "meat", "chicken only", "beef only",
        "quick", "under 20", "under 30", "fast", "easy", "simple",
        "spicy", "mild", "high protein", "low carb", "healthy",
        "give me", "suggest", "recommend", "what can i make with",
        "ninaweza kupika", "ninapenda", "nataka chaguo"
    ]):
        if user.get("awaiting_chef_chat") or any(p in m for p in [
            "vegan", "vegetarian", "meat", "chicken only", "give me",
            "suggest", "recommend", "quick", "spicy", "healthy",
            "high protein", "low carb", "what can i make", "ninaweza kupika"
        ]):
            update_user(user_id, {"awaiting_chef_chat": False})

            allowed, limit_msg = check_limit(user, "ai_chef_chats")
            if not allowed:
                return limit_msg

            pantry = get_pantry_names(user_id)
            if not pantry:
                return t("pantry_empty", lang, name=name)

            if ANTHROPIC_API_KEY:
                all_recipes = supabase.table("recipes").select(
                    "id, name, description, cuisine, meal_type, "
                    "prep_time_minutes, cook_time_minutes, difficulty, "
                    "calories_per_serving, protein_g, avg_rating, "
                    "recipe_ingredients(ingredients(name))"
                ).execute().data or []

                candidate_recipes = []
                for r in all_recipes:
                    r_ings = [ri["ingredients"]["name"].lower()
                              for ri in r.get("recipe_ingredients", [])
                              if ri.get("ingredients")]
                    if not r_ings:
                        continue
                    matches = sum(1 for i in r_ings if i in pantry)
                    if matches / len(r_ings) >= 0.5:
                        r["match_pct"] = round(matches / len(r_ings) * 100)
                        candidate_recipes.append(r)

                recipe_list = "\n".join([
                    f"- {r['name']} ({r.get('cuisine','')}, {r.get('meal_type','')}, "
                    f"{(r.get('prep_time_minutes') or 0) + (r.get('cook_time_minutes') or 0)}min, "
                    f"protein: {r.get('protein_g','?')}g, match: {r.get('match_pct',0)}%)"
                    for r in candidate_recipes[:40]
                ])

                prompt = f"""A user of a Kenyan cooking app said: "{msg}"

Their pantry contains: {", ".join(pantry)}

Available recipes they can make (at least 50% of ingredients):
{recipe_list}

Pick the 3-5 BEST recipes matching their request. Consider:
- Their specific request (vegan = no meat/fish, spicy = pilau/curry, quick = under 25min etc)
- Match percentage (higher is better)
- Variety

Return ONLY valid JSON:
{{"recipes": ["Recipe Name 1", "Recipe Name 2", "Recipe Name 3"], "message": "One friendly sentence explaining your picks"}}"""

                try:
                    resp = requests.post(
                        "https://api.anthropic.com/v1/messages",
                        headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                        json={"model": "claude-haiku-4-5-20251001", "max_tokens": 300,
                              "messages": [{"role": "user", "content": prompt}]},
                        timeout=10,
                    )
                    text = resp.json()["content"][0]["text"].strip()
                    text = re.sub(r"```json|```", "", text).strip()
                    chef_result = json.loads(text)
                    suggested_names = chef_result.get("recipes", [])
                    chef_message = chef_result.get("message", "Here are my picks for you!")

                    shown = []
                    for rname in suggested_names:
                        for r in candidate_recipes:
                            if r["name"].lower() == rname.lower():
                                shown.append(r)
                                break

                    if shown:
                        increment_usage(user_id, "ai_chef_chats")
                        option_ids = [str(r["id"]) for r in shown]
                        update_user(user_id, {"pending_recipe_options": json.dumps(option_ids)})
                        lines = [f"👨‍🍳 {chef_message}\n"]
                        for i, r in enumerate(shown, 1):
                            cuisine = r.get("cuisine", "")
                            mtype = r.get("meal_type", "")
                            total_time = (r.get("prep_time_minutes") or 0) + (r.get("cook_time_minutes") or 0)
                            rating = r.get("avg_rating")
                            stars = f"⭐{rating:.1f}" if rating else ""
                            lines.append(f"{i}️⃣ 🟢 *{r['name']}* _{cuisine} • {mtype}_ ⏱{total_time}min {stars}")
                        lines.append(f"\nReply *1*–*{len(shown)}* to see the full recipe!")
                        return "\n".join(lines)
                except Exception as e:
                    log.warning(f"Chef chat AI failed: {e}")

            matches = find_matching_recipes(pantry, user)
            if matches:
                shown = matches[:5]
                option_ids = [str(r["id"]) for r in shown]
                update_user(user_id, {"pending_recipe_options": json.dumps(option_ids)})
                lines = [f"🍳 *Here are some options for you, {name}:*\n"]
                for i, r in enumerate(shown, 1):
                    total_time = (r.get("prep_time_minutes") or 0) + (r.get("cook_time_minutes") or 0)
                    lines.append(f"{i}️⃣ 🟢 *{r['name']}* _{r.get('cuisine','')} • {r.get('meal_type','')}_  ⏱{total_time}min")
                lines.append(f"\nReply *1*–*{len(shown)}* to see the full recipe!")
                return "\n".join(lines)

            return t("no_recipe_match", lang, name=name)

    # MEAL TYPE SELECTION
    awaiting_meal = user.get("awaiting_meal_type", False)
    if awaiting_meal:
        update_user(user_id, {"awaiting_meal_type": False})

        if m in ("8", "back", "back to menu", "rudi", "menu"):
            return main_menu(name, lang)

        if m in ("7", "chat with chef", "zungumza na mpishi", "chef"):
            update_user(user_id, {"awaiting_chef_chat": True})
            if lang == "sw":
                return (
                    f"👨‍🍳 Niambie unataka nini, {name}!\n\n"
                    "Unaweza kusema:\n"
                    "💬 _'Nataka chaguo za nyama'_\n"
                    "💬 _'Kitu cha vegan'_\n"
                    "💬 _'Chakula cha haraka chini ya dakika 20'_\n"
                    "💬 _'Kitu chenye protini nyingi'_\n"
                    "💬 _'Nina kuku na nyanya, napika nini?'_"
                )
            return (
                f"👨‍🍳 Tell me what you're in the mood for, {name}!\n\n"
                "You can say things like:\n"
                "💬 _'Give me meat options'_\n"
                "💬 _'Something vegan'_\n"
                "💬 _'Something quick under 20 minutes'_\n"
                "💬 _'High protein breakfast'_\n"
                "💬 _'I have chicken and tomatoes, what can I make?'_"
            )

        if m in ("6", "saved recipes", "saved", "mapishi yangu"):
            saved = get_saved_recipes(user_id)
            return format_saved_recipes_list(saved, lang)

        if m in ("5", "surprise me", "surprise", "chochote"):
            meal_type = None

        meal_type_map = {
            "1": "breakfast", "1️⃣": "breakfast",
            "breakfast": "breakfast", "kiamsha kinywa": "breakfast", "morning": "morning",
            "2": "lunch", "2️⃣": "lunch",
            "lunch": "lunch", "chakula cha mchana": "lunch", "midday": "lunch",
            "3": "dinner", "3️⃣": "dinner",
            "dinner": "dinner", "chakula cha jioni": "dinner", "supper": "dinner",
            "4": "snack", "4️⃣": "snack",
            "snack": "snack", "vitafunio": "snack",
        }
        if m.lower() in meal_type_map:
            meal_type = meal_type_map[m.lower()]

    # NUMBERED MENU SHORTCUTS
    if not pending_options and not awaiting_meal and not user.get("awaiting_pantry_action") and not user.get("awaiting_profile_action"):
        if m.strip() in ("1", "1️⃣"):
            m = "cook"
        elif m.strip() in ("2", "2️⃣"):
            update_user(user_id, {"awaiting_pantry_action": True})
            return pantry_menu(name, lang)
        elif m.strip() in ("3", "3️⃣"):
            update_user(user_id, {"awaiting_profile_action": True})
            return profile_menu(name, lang)
        elif m.strip() in ("4", "4️⃣", "help", "msaada"):
            return main_menu(name, lang)
        elif m.strip() in ("5", "5️⃣", "exit", "bye", "goodbye", "toka"):
            return t("goodbye", lang, name=name)

    # PANTRY SUBMENU HANDLER
    if user.get("awaiting_pantry_action"):
        update_user(user_id, {"awaiting_pantry_action": False})
        if m in ("1", "view", "angalia"):
            pantry = get_user_pantry(user_id)
            if not pantry:
                return f"🗑️ Your pantry is empty, {name}!\n\nJust tell me what you have:\n_\"I have eggs, tomatoes and rice\"_"
            names = sorted([i["name"] for i in pantry])
            lines = [f"🧺 *Your Pantry* ({len(names)} items)", ""]
            lines += [f"  • {n}" for n in names]
            lines += ["", "➕ _add [ingredient]_ to add more", "➖ _remove [ingredient]_ to remove"]
            return "\n".join(lines)
        elif m in ("2", "add", "ongeza"):
            return t("pantry_add_prompt", lang, name=name)
        elif m in ("3", "remove", "ondoa"):
            return t("pantry_remove_prompt", lang)
        elif m in ("4", "shopping list", "shopping", "orodha"):
            pantry = get_pantry_names(user_id)
            near = find_near_matches(pantry, user)
            if near:
                all_missing = []
                for r in near[:5]:
                    all_missing += r.get("missing", [])
                unique_missing = list(dict.fromkeys(all_missing))[:10]
                if unique_missing:
                    create_shopping_list(user_id, unique_missing, "Pantry Top-Up")
                    return format_shopping_list(unique_missing, "Pantry Top-Up")
            return t("shopping_list_full", lang)
        elif m in ("5", "photo", "picha"):
            return t("pantry_photo_prompt", lang)
        elif m in ("6", "back", "rudi"):
            return main_menu(name, lang)
        else:
            update_user(user_id, {"awaiting_pantry_action": True})
            return pantry_menu(name, lang)

    # PROFILE SUBMENU HANDLER
    if user.get("awaiting_profile_action"):
        update_user(user_id, {"awaiting_profile_action": False})
        if m in ("1", "view profile", "view", "angalia wasifu", "angalia"):
            allergies = ", ".join(user.get("allergies") or []) or "None"
            liked = ", ".join(user.get("liked_meals") or []) or "Not specified"
            disliked = ", ".join(user.get("disliked_meals") or []) or "None"
            budget = (user.get("budget") or "Not set").title()
            cuisines = ", ".join(user.get("preferred_cuisines") or []) or "Kenyan"
            style = (user.get("cooking_style") or "daily").replace("_", " ").title()
            return (
                f"👤 *Your Profile*\n\n"
                f"🙋 Name: {name}\n"
                f"🚫 Allergies: {allergies}\n"
                f"❤️ Loves: {liked}\n"
                f"👎 Avoids: {disliked}\n"
                f"💰 Budget: {budget}\n"
                f"🌍 Cuisines: {cuisines}\n"
                f"🍳 Cooking style: {style}\n\n"
                "Reply *2* to edit any of these."
            )
        elif m in ("2", "edit", "hariri", "edit profile", "update"):
            update_user(user_id, {"onboarding_complete": False, "onboarding_step": 0})
            reply, _ = handle_onboarding({**user, "onboarding_complete": False, "onboarding_step": 0}, m)
            return reply
        elif m in ("3", "nutrition", "lishe", "macros", "calories"):
            return get_nutrition_summary(user_id, lang, user=user)
        elif m in ("4", "saved recipes", "saved", "mapishi yangu", "favourites"):
            saved = get_saved_recipes(user_id)
            return format_saved_recipes_list(saved, lang)
        elif m in ("5", "back", "rudi"):
            return main_menu(name, lang)
        else:
            update_user(user_id, {"awaiting_profile_action": True})
            return profile_menu(name, lang)

    # PHOTO CONFIRMATION
    pending = user.get("pending_photo_ingredients")
    if pending and m in ("yes", "no", "cancel") or (pending and m.startswith("yes but")):
        if m == "no" or m == "cancel":
            update_user(user_id, {"pending_photo_ingredients": None})
            return f"👍 No problem, {name}! Nothing was added."

        try:
            found = json.loads(pending)
        except Exception:
            found = []

        skip = []
        if "skip" in m:
            skip_part = m.split("skip", 1)[1]
            skip = [s.strip() for s in re.split(r"and|,", skip_part) if s.strip()]
            found = [i for i in found if not any(sk in i.lower() for sk in skip)]

        update_user(user_id, {"pending_photo_ingredients": None})
        added, not_found = add_ingredients(user_id, found)
        return format_pantry_update("add", added, not_found, name)

    # HELP / HI — contextual re-entry
    if m in ("help", "menu", "start", "hi", "hello", "hey", "msaada", "habari"):
        return handle_reentry(user, m)

    # PROFILE VIEW
    if m in ("profile", "my profile", "settings"):
        allergies = ", ".join(user.get("allergies") or []) or "None"
        liked = ", ".join(user.get("liked_meals") or []) or "Not specified"
        disliked = ", ".join(user.get("disliked_meals") or []) or "None"
        budget = (user.get("budget") or "Not set").title()
        cuisines = ", ".join(user.get("preferred_cuisines") or []) or "Kenyan"
        style = (user.get("cooking_style") or "daily").replace("_", " ").title()
        return (
            f"👤 *Your Profile*\n\n"
            f"🙋 Name: {name}\n"
            f"🚫 Allergies: {allergies}\n"
            f"❤️ Loves: {liked}\n"
            f"👎 Avoids: {disliked}\n"
            f"💰 Budget: {budget}\n"
            f"🌍 Cuisines: {cuisines}\n"
            f"🍳 Cooking style: {style}\n\n"
            "Type *edit profile* to update any of these."
        )

    # EDIT PROFILE
    if m in ("edit profile", "update profile", "reset profile"):
        update_user(user_id, {"onboarding_complete": False, "onboarding_step": 0})
        reply, _ = handle_onboarding({**user, "onboarding_step": 0}, msg)
        return reply

    # HOSTING / PARTY PLANNING — active state
    if user.get("hosting_step"):
        return handle_hosting_state(user, msg)

    # HOSTING / PARTY PLANNING — trigger
    if re.search(
        r"i(?:'?m| am) hosting|hosting party|party planning|plan.*party|host.*dinner|host.*lunch"
        r"|ninataka kupanga karamu|napanga karamu|ninahost|nataka kuhost"
        r"|hosting|ninaandaa karamu",
        m, re.IGNORECASE
    ):
        return start_hosting_flow(user)

    # HOSTING SHOPPING LIST (premium)
    if re.search(r"host(?:ing)? shopping list|orodha.*karamu|karamu.*orodha", m, re.IGNORECASE):
        event_id = user.get("hosting_event_id")
        if not event_id:
            # Try to find their most recent hosting event
            try:
                ev_res = supabase.table("hosting_events").select("id").eq(
                    "user_id", user_id
                ).order("created_at", desc=True).limit(1).execute()
                event_id = ev_res.data[0]["id"] if ev_res.data else None
            except Exception:
                event_id = None
        if event_id:
            return generate_host_shopping_list(user, event_id)
        return ("Panga karamu kwanza! Andika *ninataka kupanga karamu*." if lang == "sw"
                else "Plan an event first! Type *I'm hosting* to start.")

    # COOK-AHEAD SCHEDULE
    if re.search(
        r"cook.?ahead|cook ahead schedule|prep schedule|kupika mapema|ratiba.*kupika|prepara.*karamu",
        m, re.IGNORECASE
    ):
        event_id = user.get("hosting_event_id")
        if not event_id:
            try:
                ev_res = supabase.table("hosting_events").select("id").eq(
                    "user_id", user_id
                ).order("created_at", desc=True).limit(1).execute()
                event_id = ev_res.data[0]["id"] if ev_res.data else None
            except Exception:
                event_id = None
        if event_id:
            try:
                ev_res = supabase.table("hosting_events").select("*").eq("id", event_id).single().execute()
                return generate_cook_ahead_schedule(user, ev_res.data)
            except Exception as e:
                log.error(f"cook_ahead fetch failed: {e}")
        return ("Panga karamu kwanza! Andika *ninataka kupanga karamu*." if lang == "sw"
                else "Plan an event first! Type *I'm hosting* to start.")

    # ── UPGRADE / PAYMENT TRIGGERS ────────────────────────────────────────────

    # Upgrade offer
    if re.search(r"^(upgrade|premium|bei|bei yenu|pricing|ngapi|how much|jinsi ya kulipa)$",
                 m, re.IGNORECASE):
        return handle_upgrade_command(user)

    # Renew (same as upgrade for now)
    if re.search(r"^(renew|renew premium|ongeza|endelea|continue premium)$", m, re.IGNORECASE):
        return handle_upgrade_command(user)

    # STK push trigger
    if re.search(r"^(pay|lipa|pay now|lipa sasa)$", m, re.IGNORECASE):
        return handle_pay_command(user)

    # Manual payment trigger
    if re.search(r"^(pay manually|lipa manually|manual payment|lipa mwenyewe)$",
                 m, re.IGNORECASE):
        return handle_pay_manual_command(user)

    # M-Pesa confirmation code (10–12 alphanumeric chars, typical format: QHX2K9ABC1)
    if re.match(r"^[A-Z0-9]{8,13}$", m) and user.get("pending_payment_id"):
        return handle_mpesa_code(user, m)

    # PANTRY COMMAND
    if m in ("pantry", "ingredients", "my pantry", "my ingredients", "🧺"):
        update_user(user_id, {"awaiting_pantry_action": True})
        return pantry_menu(name, lang)

    # PROFILE COMMAND
    if m in ("profile", "my profile", "settings", "wasifu", "👤"):
        update_user(user_id, {"awaiting_profile_action": True})
        return profile_menu(name, lang)

    # PANTRY VIEW (direct)
    if m in ("view pantry", "angalia pantry"):
        pantry = get_user_pantry(user_id)
        if not pantry:
            return (
                f"🗑️ Your pantry is empty, {name}!\n\n"
                "Just tell me what you have at home:\n"
                "💬 _\"I have eggs, tomatoes and onions\"_\n"
                "💬 _\"Just bought some chicken and rice\"_"
            )
        names = sorted([i["name"] for i in pantry])
        lines = [f"🧺 *Your Pantry* ({len(names)} items)", ""]
        lines += [f"  • {n}" for n in names]
        lines += [
            "",
            "💬 Tell me what you bought to add items",
            "💬 Tell me what you used up to remove items",
            "🍳 Reply *cook* for a recipe!",
        ]
        return "\n".join(lines)

    # MEAL PREP PLAN (premium only)
    if "meal prep" in m or "weekly plan" in m or "week plan" in m:
        if not is_premium(user):
            if lang == "sw":
                return (
                    f"📅 Mpango wa wiki ni kipengele cha *Premium*!\n\n"
                    f"Pata Premium kwa {PREMIUM_PRICE} na upate mpango kamili wa wiki.\n\n"
                    "Andika *premium* kujua zaidi! ⭐"
                )
            return (
                f"📅 Weekly meal plans are a *Premium* feature!\n\n"
                f"Upgrade for {PREMIUM_PRICE} to get a full weekly plan tailored to your pantry.\n\n"
                "Reply *premium* to learn more! ⭐"
            )
        pantry = get_household_pantry_names(user)
        if not pantry:
            return f"😅 Your pantry is empty, {name}! Tell me what you have at home first."
        return generate_meal_plan(user, pantry)

    # SAVE RECIPE
    if m.startswith("save "):
        recipe_name = msg[5:].strip()
        return save_recipe_by_name(user_id, recipe_name, name) if recipe_name else "Tell me which recipe to save:\n_save Pilau_"

    # SAVED RECIPES — list
    if m in ("saved", "favourites", "favorites", "my recipes", "saved recipes",
             "mapishi yangu", "mapishi yaliyohifadhiwa"):
        saved = get_saved_recipes(user_id)
        return format_saved_recipes_list(saved, lang)

    # VIEW A SPECIFIC SAVED RECIPE — "recipe 3" / "mapishi 3"
    _recipe_num = re.match(r"^(?:recipe|mapishi)\s+(\d+)$", m)
    if _recipe_num:
        num = int(_recipe_num.group(1))
        rec = get_saved_recipe_by_number(user_id, num)
        if rec:
            update_user(user_id, {
                "last_recipe_title": rec["title"],
                "last_recipe_text": rec.get("recipe_text", ""),
                "last_recipe_meal_type": rec.get("meal_type"),
                "last_recipe_cuisine": rec.get("cuisine"),
            })
            header = f"📖 *{rec['title']}*\n\n"
            body = rec.get("recipe_text") or "(No recipe text saved)"
            return header + body + "\n\n💾 Reply *save* to re-save, or *cook* for new ideas."
        return (f"❌ Recipe #{num} not found. Type *my recipes* to see your list."
                if lang == "en" else
                f"❌ Mapishi #{num} hayapatikani. Andika *mapishi yangu* kuona orodha.")

    # MY PRICES
    if m in ("my prices", "bei zangu", "prices", "ingredient prices"):
        return format_my_prices(user_id, lang)

    # SET A PRICE — "price chicken 350" / "price rice 120 kg" / "bei kuku 350"
    _price_set = re.match(
        r"^(?:price|bei)\s+([a-z\s]+?)\s+([\d.]+)(?:\s+(\w+))?$", m)
    if _price_set:
        ing = _price_set.group(1).strip()
        try:
            price = float(_price_set.group(2))
        except ValueError:
            price = 0
        unit = _price_set.group(3) or "unit"
        if price > 0:
            return set_user_price(user_id, ing, price, unit)

    # REMOVE A PRICE — "remove price chicken" / "ondoa bei kuku"
    _price_rm = re.match(r"^(?:remove price|delete price|ondoa bei)\s+(.+)$", m)
    if _price_rm:
        return remove_user_price(user_id, _price_rm.group(1).strip())

    # MEAL PLAN — "plan my week" / "panga wiki" / "my meal plan" / "ratiba yangu"
    if re.search(r"plan my week|plan the week|panga wiki|meal plan|ratiba yangu|my plan|week plan", m):
        existing = get_active_meal_plan(user_id)
        if existing and existing.get("items"):
            return format_meal_plan(existing, lang)
        pantry = get_household_pantry_names(user)
        return generate_meal_plan(user, pantry)

    # CHANGE MEAL PLAN ITEM — "change Monday dinner to pilau" / "badilisha Jumatatu"
    _change_plan = re.match(
        r"(?:change|swap|badilisha|replace)\s+(\w+)\s+(breakfast|lunch|dinner|kiamsha|mchana|jioni)\s+(?:to\s+)?(.+)",
        m, re.IGNORECASE)
    if _change_plan:
        day_raw = _change_plan.group(1).lower()
        meal_raw = _change_plan.group(2).lower()
        recipe_name = _change_plan.group(3).strip()
        day_map = {d.lower(): i for i, d in enumerate(DAYS_EN)}
        day_map.update({d.lower(): i for i, d in enumerate(DAYS_SW)})
        meal_map = {"kiamsha": "breakfast", "mchana": "lunch", "jioni": "dinner"}
        meal_type = meal_map.get(meal_raw, meal_raw)
        day_idx = day_map.get(day_raw)
        plan = get_active_meal_plan(user_id)
        if plan and day_idx is not None:
            # Try to find the recipe in DB first
            matches = find_matching_recipes(get_household_pantry_names(user), user, meal_type=meal_type)
            matched = next((r for r in matches if recipe_name.lower() in r["name"].lower()), None)
            set_meal_plan_item(plan["id"], user_id, day_idx, meal_type,
                               matched["name"] if matched else recipe_name.title(),
                               recipe_id=matched["id"] if matched else None)
            day_name = DAYS_SW[day_idx] if lang == "sw" else DAYS_EN[day_idx]
            return (f"✅ Nimebadilisha *{day_name} {meal_type}* kuwa *{recipe_name.title()}*. 👍"
                    if lang == "sw" else
                    f"✅ Changed *{day_name} {meal_type}* to *{recipe_name.title()}*. 👍")
        return t("error_generic", lang)

    # SHOPPING LIST — view current list
    if re.search(r"^(?:shopping list|orodha ya ununuzi|my list|orodha yangu|show list|nini cha kununua)$", m):
        # If they have a meal plan, offer plan-based list; else show manual list
        plan = get_active_meal_plan(user_id)
        if plan and plan.get("items"):
            return generate_shopping_list_from_plan(user_id, user)
        return format_shopping_list_status(user_id, lang)

    # ADD TO SHOPPING LIST — "add milk to list" / "add to shopping list: eggs, bread"
    _add_list = re.search(r"(?:add|ongeza)\s+(.+?)\s+(?:to (?:my )?(?:shopping )?list|kwenye orodha)", m)
    if _add_list:
        raw_items = [i.strip() for i in re.split(r"[,&]| and | na ", _add_list.group(1)) if i.strip()]
        added = add_to_shopping_list(user_id, raw_items, source="manual")
        if lang == "sw":
            return f"✅ Nimeongeza *{', '.join(raw_items)}* kwenye orodha yako ya ununuzi. 🛒\nAndika *orodha ya ununuzi* kuona."
        return f"✅ Added *{', '.join(raw_items)}* to your shopping list. 🛒\nType *shopping list* to view."

    # DONE SHOPPING / MARK BOUGHT — handled via receipt photo mainly, but text fallback
    if re.search(r"^(?:done shopping|nimemaliza kununua|finished shopping|nimefika nyumbani)$", m):
        items = get_shopping_list_items(user_id, status="pending")
        if not items:
            return ("🛒 Orodha yako ya ununuzi iko tupu tayari." if lang == "sw"
                    else "🛒 Your shopping list is already empty.")
        names = [i["ingredient_name"] for i in items]
        # Mark all as bought and add to pantry
        mark_shopping_items_bought(user_id, names)
        added, _ = add_ingredients(user_id, names)
        return ("✅ Vizuri! Nimeweka vitu vyote kwenye pantry yako.\n\n"
                f"Nimeongeza: {', '.join(added[:10])}" if lang == "sw" else
                f"✅ Great! I've added everything to your pantry.\n\n"
                f"Added: {', '.join(added[:10])}")

    # RECEIPT SCAN — unmatched list items response (bought/skip/carry)
    pending_unmatched_raw = user.get("pending_receipt_unmatched")
    if pending_unmatched_raw:
        try:
            unmatched = json.loads(pending_unmatched_raw)
        except Exception:
            unmatched = []
        if unmatched:
            ml = m.lower()
            actions: dict[int, str] = {}
            for action_word, action_key in [
                (r"bought|imenunuliwa|buy", "bought"),
                (r"skip|ruka|remove", "skip"),
                (r"carry|beba|keep|next", "carry"),
            ]:
                for hit in re.finditer(rf"(?:{action_word})\s+([\d,\s]+)", ml):
                    for n in re.findall(r"\d+", hit.group(1)):
                        actions[int(n)] = action_key
            if re.search(r"(?:all|zote)\s*(?:bought|imenunuliwa|buy)", ml):
                actions = {i + 1: "bought" for i in range(len(unmatched))}
            elif re.search(r"(?:skip|ruka)\s*(?:all|zote)", ml):
                actions = {i + 1: "skip" for i in range(len(unmatched))}
            elif re.search(r"(?:carry|beba)\s*(?:all|zote)", ml):
                actions = {i + 1: "carry" for i in range(len(unmatched))}

            if actions:
                bought_names, skip_names = [], []
                for idx_i, name_item in enumerate(unmatched, start=1):
                    act = actions.get(idx_i, "carry")
                    if act == "bought":
                        bought_names.append(name_item)
                    elif act == "skip":
                        skip_names.append(name_item)
                if bought_names:
                    add_ingredients_by_name(user_id, bought_names)
                    mark_shopping_items_bought(user_id, bought_names)
                if skip_names:
                    try:
                        for sn in skip_names:
                            supabase.table("shopping_list_items").update(
                                {"status": "skipped"}
                            ).eq("user_id", user_id).ilike(
                                "ingredient_name", sn
                            ).eq("status", "pending").execute()
                    except Exception as e:
                        log.error(f"Receipt skip failed: {e}")
                update_user(user_id, {"pending_receipt_unmatched": None})
                parts = []
                if bought_names:
                    parts.append(("✅ Nimeongeza kwenye pantry" if lang == "sw"
                                  else "✅ Added to pantry") + f": {', '.join(bought_names)}")
                if skip_names:
                    parts.append(("🗑️ Imetolewa kwenye orodha" if lang == "sw"
                                  else "🗑️ Removed from list") + f": {', '.join(skip_names)}")
                carried = [unmatched[i - 1] for i in range(1, len(unmatched) + 1)
                           if actions.get(i, "carry") == "carry"]
                if carried:
                    parts.append(("📋 Imebaki kwa wiki ijayo" if lang == "sw"
                                  else "📋 Kept for next shop") + f": {', '.join(carried)}")
                return "\n".join(parts) if parts else ("✅ Done!" if lang == "en" else "✅ Imekamilika!")

    # RECEIPT SCAN — extra items response (all / numbers / no)
    pending_extras_raw = user.get("pending_receipt_extras")
    if pending_extras_raw:
        try:
            extras = json.loads(pending_extras_raw)
        except Exception:
            extras = []
        if extras:
            ml = m.lower()
            if re.search(r"^(?:no|hapana|skip|ruka)$", ml):
                update_user(user_id, {"pending_receipt_extras": None})
                return ("❌ Sawa, nimeziruka." if lang == "sw" else "❌ OK, skipped them all.")
            chosen: list[str] = []
            if re.search(r"^(?:all|zote|yes|ndiyo)$", ml):
                chosen = list(extras)
            else:
                for n in re.findall(r"\d+", ml):
                    idx_e = int(n) - 1
                    if 0 <= idx_e < len(extras):
                        chosen.append(extras[idx_e])
            if chosen:
                update_user(user_id, {"pending_receipt_extras": None})
                add_ingredients_by_name(user_id, chosen)
                if lang == "sw":
                    return f"✅ Nimeongeza kwenye pantry yako: {', '.join(chosen)} 🎉"
                return f"✅ Added to your pantry: {', '.join(chosen)} 🎉"

    # MOOD RESPONSE — if awaiting mood
    if user.get("awaiting_mood_response"):
        return handle_mood_query(user, msg, meal_type=user.get("mood_meal_type"))

    # NOTIFICATION / REMINDER SETTINGS
    if re.search(
        r"notification|reminder|remind|expiry reminder|meal plan.*remind|shopping.*remind"
        r"|arifa|ukumbusho|turn off.*expiry|turn off.*reminder|turn on.*reminder"
        r"|set.*reminder|change.*reminder|my reminders|my notifications",
        m,
    ):
        return handle_notification_settings(user, msg)

    # BUDGET COOKING — "cook on budget 500" / "I have Ksh 500" / "budget cook 500"
    _budget = re.search(
        r"(?:budget\s*cook|cook\s*on\s*budget|i\s*have\s*ksh|nina\s*ksh|budget)\s*[\s:]?\s*([\d,]+)",
        m)
    if _budget:
        try:
            budget = float(_budget.group(1).replace(",", ""))
        except ValueError:
            budget = 0
        if budget > 0:
            pantry = get_household_pantry_names(user)
            return budget_cook_prompt(budget, pantry, user)

    # RECIPE / MEAL TYPE from direct text
    if meal_type is None:
        if any(w in m for w in ["breakfast", "morning", "brunch"]):
            meal_type = "breakfast"
        elif any(w in m for w in ["lunch", "midday", "afternoon"]):
            meal_type = "lunch"
        elif any(w in m for w in ["dinner", "supper", "evening"]):
            meal_type = "dinner"
        elif "snack" in m:
            meal_type = "snack"

    # CREATE RECIPE (before cook trigger)
    if any(p in m for p in ["create recipe", "generate recipe", "make me a recipe", "invent a recipe", "tengeneza recipe", "unda mapishi"]):
        pantry = get_household_pantry_names(user)
        if not pantry:
            return t("ai_recipe_no_pantry", lang)
        if not ANTHROPIC_API_KEY:
            return t("ai_recipe_no_key", lang)
        ai_recipe = generate_ai_recipe(pantry, user, meal_type)
        if ai_recipe:
            return t("ai_recipe_intro", lang) + format_recipe_with_followup(ai_recipe, user_id, lang=lang)
        return t("ai_recipe_fail", lang)

    if any(p in m.split() for p in ["cook", "hungry", "food", "eat"]) or \
       any(p in m for p in ["what are we", "what's cooking", "whats cooking", "nini tunachopika"]) and not meal_type:
        update_user(user_id, {"awaiting_meal_type": True})
        if lang == "sw":
            return (
                f"Tunapika nini leo, {name}? 🍳\n\n"
                "1️⃣ 🌅 *Kiamsha kinywa* — Breakfast\n"
                "2️⃣ ☀️ *Chakula cha mchana* — Lunch\n"
                "3️⃣ 🌙 *Chakula cha jioni* — Dinner\n"
                "4️⃣ 🍿 *Vitafunio* — Snack\n"
                "5️⃣ 🎲 *Chochote* — Surprise me!\n"
                "6️⃣ ⭐ *Mapishi yangu* — Saved recipes\n"
                "7️⃣ 👨‍🍳 *Zungumza na mpishi* — vegan, kali, ya haraka...\n"
                "8️⃣ 👋 *Rudi* — Back to menu"
            )
        return (
            f"What are we cooking today, {name}? 🍳\n\n"
            "1️⃣ 🌅 *Breakfast*\n"
            "2️⃣ ☀️ *Lunch*\n"
            "3️⃣ 🌙 *Dinner*\n"
            "4️⃣ 🍿 *Snack*\n"
            "5️⃣ 🎲 *Surprise me!*\n"
            "6️⃣ ⭐ *Saved recipes*\n"
            "7️⃣ 👨‍🍳 *Chat with chef* — vegan, spicy, quick...\n"
            "8️⃣ 👋 *Back to menu*"
        )

    if meal_type or m in ("5", "surprise me", "surprise", "chochote"):
        if m in ("5", "surprise me", "surprise", "chochote"):
            meal_type = None
        allowed, limit_msg = check_limit(user, "recipe_suggestions")
        if not allowed:
            return limit_msg
        pantry = get_household_pantry_names(user)
        if not pantry:
            return (
                f"Hey {name}! What do you have at home right now? 🥕\n\n"
                "Just tell me naturally:\n"
                "_\"I have eggs, rice and some tomatoes\"_"
            )

        matches = find_matching_recipes(pantry, user, meal_type=meal_type)
        matches.sort(key=lambda r: (-(r.get("avg_rating") or 0), -r.get("match_score", 0)))

        near = find_near_matches(pantry, user, meal_type=meal_type)
        near.sort(key=lambda r: (len(r.get("missing", [])), -(r.get("avg_rating") or 0)))

        all_options = []
        for r in matches:
            r["is_perfect"] = True
            all_options.append(r)
        for r in near:
            if len(all_options) >= 5:
                break
            r["is_perfect"] = False
            all_options.append(r)

        if all_options:
            shown = all_options[:5]
            option_ids = [str(r["id"]) for r in shown]
            update_user(user_id, {"pending_recipe_options": json.dumps(option_ids)})

            label = f"*{meal_type.title()} Ideas*" if meal_type else "*What can you make?*"
            lines = [f"🍳 {label}\n"]

            for i, r in enumerate(shown, 1):
                is_perfect = r.get("is_perfect", True)
                status = "🟢" if is_perfect else "🟡"
                name_str = f"*{r['name']}*"
                cuisine = r.get("cuisine", "")
                mtype = r.get("meal_type", "")
                tag = f"_{cuisine} • {mtype}_" if cuisine and mtype else ""
                prep = r.get("prep_time_minutes") or 0
                cook_t = r.get("cook_time_minutes") or 0
                total_time = prep + cook_t
                timing = f"⏱ {total_time}min" if total_time else ""
                rating = r.get("avg_rating")
                stars = f"⭐{rating:.1f}" if rating else ""
                missing = r.get("missing", [])
                missing_str = f"🟡 missing: {', '.join(missing)}" if missing else ""

                detail_parts = [p for p in [tag, timing, stars] if p]
                detail = "  ".join(detail_parts)

                lines.append(f"{i}️⃣  {status} {name_str}")
                if detail:
                    lines.append(f"    {detail}")
                if missing_str:
                    lines.append(f"    {missing_str}")
                lines.append("")

            num = len(shown)
            lines.append(f"Reply *1*–*{num}* to see the full recipe!")
            if len(matches) == 0:
                lines.append("✨ Or *create recipe* for a custom AI one!")
            increment_usage(user_id, "recipe_suggestions")
            return "\n".join(lines)

        if ANTHROPIC_API_KEY:
            ai_recipe = generate_ai_recipe(pantry, user, meal_type)
            if ai_recipe:
                try:
                    supabase.table("user_recipe_suggestions").insert({
                        "user_id": user_id, "recipe_id": ai_recipe["id"]
                    }).execute()
                    supabase.table("ai_recipe_log").insert({
                        "user_id": user_id,
                        "pantry_snapshot": json.dumps(pantry),
                        "recipe_id": ai_recipe["id"],
                    }).execute()
                except Exception:
                    pass
                return "✨ *I created a recipe just for you!*\n\n" + format_recipe_with_followup(ai_recipe, user_id, lang=lang)

        return (
            f"🤔 I couldn't find anything matching your pantry right now, {name}.\n\n"
            "What else do you have at home? Just tell me naturally!"
        )

    # NATURAL LANGUAGE PANTRY DETECTION
    is_pantry_msg = looks_like_pantry_message(m) or (
        "," in msg and len(msg.split(",")) > 3 and
        not any(k in m for k in RECIPE_KEYWORDS + EXPLICIT_COMMANDS)
    )

    if m in ("skip", "ruka", "later", "baadaye"):
        return main_menu(name, lang)

    if is_pantry_msg:
        if user.get("awaiting_meal_type") or user.get("awaiting_pantry_action"):
            update_user(user_id, {
                "awaiting_meal_type": False,
                "awaiting_pantry_action": False,
            })
        all_ingredients = get_all_ingredient_names()
        result = parse_pantry_intent(msg, all_ingredients)
        intent = result.get("intent", "none")
        ingredients = result.get("ingredients", [])

        if intent == "add" and ingredients:
            added, not_found = add_ingredients(user_id, ingredients)
            pantry_count = len(get_user_pantry(user_id))
            show_menu = pantry_count <= len(added)
            return format_pantry_update("add", added, not_found, name, show_menu=show_menu, lang=lang)

        if intent == "remove" and ingredients:
            removed, not_found = remove_ingredients(user_id, ingredients)
            return format_pantry_update("remove", removed, not_found, name, lang=lang)

    # PRIVACY & DATA COMMANDS
    if m in ("my data", "privacy", "delete my account", "delete account", "futa akaunti", "data yangu"):
        allergies = ", ".join(user.get("allergies") or []) or "None"
        return (
            f"🔒 *Your Data & Privacy*\n\n"
            f"Here's what Tunapika stores about you:\n\n"
            f"• Name: {name}\n"
            f"• WhatsApp number (your identifier)\n"
            f"• Dietary preferences & allergies: {allergies}\n"
            f"• Pantry ingredients\n"
            f"• Message history\n"
            f"• Recipe ratings and saved recipes\n\n"
            "We never sell your data or share it with third parties.\n\n"
            "To delete all your data reply *confirm delete account*.\n"
            "This is permanent and cannot be undone."
        )

    if m in ("confirm delete account", "thibitisha kufuta"):
        try:
            supabase.table("user_pantry_items").delete().eq("user_id", user_id).execute()
            supabase.table("saved_recipes").delete().eq("user_id", user_id).execute()
            supabase.table("recipe_ratings").delete().eq("user_id", user_id).execute()
            supabase.table("message_logs").delete().eq("user_id", user_id).execute()
            supabase.table("shopping_lists").delete().eq("user_id", user_id).execute()
            supabase.table("user_recipe_suggestions").delete().eq("user_id", user_id).execute()
            supabase.table("users").delete().eq("id", user_id).execute()
            log.info(f"🗑️ Account deleted for {user.get('whatsapp_number', user_id)}")
            return (
                "✅ Your account and all associated data has been permanently deleted.\n\n"
                "We're sorry to see you go. If you ever want to come back, "
                "just send us a message and we'll start fresh. 👋"
            )
        except Exception as e:
            log.error(f"Delete account failed: {e}")
            return "❌ Something went wrong deleting your account. Please try again or contact support."

    # SHOPPING LIST
    if "shopping list" in m or m == "shopping":
        pantry = get_pantry_names(user_id)
        if "for " in m:
            recipe_name = m.split("for ", 1)[1].strip()
            return shopping_list_for_recipe(recipe_name, user_id, pantry)
        near = find_near_matches(pantry, user)
        if near:
            all_missing = []
            for r in near[:5]:
                all_missing += r.get("missing", [])
            unique_missing = list(dict.fromkeys(all_missing))[:10]
            if unique_missing:
                create_shopping_list(user_id, unique_missing, "Pantry Top-Up")
                return format_shopping_list(unique_missing, "Pantry Top-Up")
        return t("shopping_list_full", lang)

    # DONE SHOPPING
    if "done shopping" in m or m in ("done", "back from shopping"):
        shopping = get_shopping_list(user_id)
        if not shopping:
            return t("no_active_shopping_list", lang)
        items = json.loads(shopping.get("items", "[]")) if isinstance(shopping.get("items"), str) else shopping.get("items", [])
        added, not_found = add_ingredients(user_id, items)
        supabase.table("shopping_lists").update({"is_complete": True}).eq("id", shopping["id"]).execute()
        lines = ["🎉 Welcome back! Added to your pantry:"]
        lines += [f"  • {i}" for i in added]
        if not_found:
            lines += ["\n❓ Couldn't find:", *[f"  • {i}" for i in not_found]]
        lines += ["\nReply *cook* to see what you can make now! 🍳"]
        return "\n".join(lines)

    # NUTRITION (premium only)
    if any(p in m for p in ["nutrition", "calories", "macros", "health stats", "lishe"]):
        if not is_premium(user):
            if lang == "sw":
                return (
                    f"📊 Muhtasari wa lishe ni kipengele cha *Premium*!\n\n"
                    f"Pata Premium kwa {PREMIUM_PRICE} ufuatilie lishe yako.\n\n"
                    "Andika *premium* kujua zaidi! ⭐"
                )
            return (
                f"📊 Nutrition summaries are a *Premium* feature!\n\n"
                f"Upgrade for {PREMIUM_PRICE} to track your daily nutrition.\n\n"
                "Reply *premium* to learn more! ⭐"
            )
        return get_nutrition_summary(user_id, lang, user=user)

    # HOUSEHOLD / SHARED PANTRY
    if m in ("household", "shared pantry", "family pantry", "familia", "nyumba",
             "create household", "create family", "unda kikundi",
             "leave household", "leave family", "toka kikundi") or m.startswith("join "):
        result = handle_household(msg, user)
        if result:
            return result

    # PREMIUM INFO
    if m in ("premium", "upgrade", "subscribe", "bei", "bei ya premium"):
        return upgrade_info(lang)

    # PAY / LIPA — trigger M-Pesa STK push
    if m in ("pay", "lipa", "nunua", "buy premium", "subscribe now"):
        if is_premium(user):
            if lang == "sw":
                return f"⭐ Tayari una Premium, {name}! Asante 🙏"
            return f"⭐ You're already on Premium, {name}! Thank you 🙏"
        if not MPESA_CONSUMER_KEY or not MPESA_CALLBACK_URL:
            if lang == "sw":
                return "😕 Malipo ya M-Pesa hayajaandaliwa bado. Jaribu tena baadaye."
            return "😕 M-Pesa payments are not configured yet. Please try again later."
        phone = user.get("whatsapp_number", "")
        if lang == "sw":
            pending_msg = (
                f"💳 Tuma Ksh {PREMIUM_AMOUNT} kwa M-Pesa...\n\n"
                "Angalia simu yako kwa ombi la M-Pesa! 📱\n"
                "_Weka PIN yako ya M-Pesa kukamilisha malipo._"
            )
        else:
            pending_msg = (
                f"💳 Sending Ksh {PREMIUM_AMOUNT} M-Pesa request...\n\n"
                "Check your phone for the M-Pesa prompt! 📱\n"
                "_Enter your M-Pesa PIN to complete payment._"
            )
        result = mpesa_stk_push(phone, user_id, PREMIUM_AMOUNT)
        if result["success"]:
            return pending_msg
        else:
            log.warning(f"STK push failed: {result.get('error')}")
            if lang == "sw":
                return "😕 Ombi la M-Pesa halikufanikiwa. Hakikisha nambari yako ya simu iko sahihi na ujaribu tena."
            return "😕 M-Pesa request failed. Please ensure your number is correct and try again."

    # MY PLAN / TIER STATUS
    if m in ("my plan", "my tier", "plan yangu", "subscription", "account"):
        tier = user.get("tier", "free")
        expires = user.get("premium_expires_at", "")
        if is_premium(user):
            if lang == "sw":
                return f"⭐ Wewe ni mtumiaji wa *Premium*! Asante, {name} 🙏\n\nMuda wa kumalizika: {expires[:10] if expires else 'haujawekwa'}\n\nFurahia vipengele vyote bila kikomo!"
            return f"⭐ You're on *Premium*, {name}! Thank you 🙏\n\nExpires: {expires[:10] if expires else 'not set'}\n\nEnjoy all features without limits!"
        else:
            usage = get_daily_usage(user["id"])
            if lang == "sw":
                return (
                    f"📋 *Mpango wako: Bure*\n\n"
                    f"Matumizi ya leo:\n"
                    f"• Mapendekezo ya mapishi: {usage.get('recipe_suggestions', 0)}/5\n"
                    f"• Uchanganuzi wa picha: {usage.get('photo_scans', 0)}/2\n"
                    f"• Mazungumzo na mpishi: {usage.get('ai_chef_chats', 0)}/3\n\n"
                    "Andika *premium* kupata vipengele zaidi! ⭐"
                )
            return (
                f"📋 *Your plan: Free*\n\n"
                f"Today's usage:\n"
                f"• Recipe suggestions: {usage.get('recipe_suggestions', 0)}/5\n"
                f"• Photo scans: {usage.get('photo_scans', 0)}/2\n"
                f"• Chat with Chef: {usage.get('ai_chef_chats', 0)}/3\n\n"
                "Reply *premium* to unlock everything! ⭐"
            )

    # DEFAULT FALLBACK
    return (
        f"🤔 I didn't quite get that, {name}.\n\n"
        "You can tell me things like:\n"
        "💬 _\"I have eggs and tomatoes\"_ — to update your pantry\n"
        "💬 _\"I finished the rice\"_ — to remove items\n"
        "💬 _\"cook\"_ — to get a recipe\n\n"
        "Or type *help* to see everything I can do!"
    )


# ── Photo analysis ─────────────────────────────────────────────────────────────

def fetch_image_as_base64(url: str, media_type: str) -> str | None:
    try:
        twilio_sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
        twilio_token = os.environ.get("TWILIO_AUTH_TOKEN", "")
        auth = (twilio_sid, twilio_token) if twilio_sid and twilio_token else None
        log.info(f"📸 Fetching image from Twilio | SID set: {bool(twilio_sid)} | Token set: {bool(twilio_token)}")
        resp = requests.get(url, auth=auth, timeout=15)
        log.info(f"📸 Image fetch status: {resp.status_code}")
        resp.raise_for_status()
        return base64.standard_b64encode(resp.content).decode("utf-8")
    except Exception as e:
        log.warning(f"Image fetch failed: {e}")
        return None


def analyse_photo_with_claude(image_b64: str, media_type: str, known_ingredients: list[str]) -> dict:
    if not ANTHROPIC_API_KEY:
        return {"ingredients_found": [], "image_type": "other"}

    known_str = ", ".join(known_ingredients[:150])
    prompt = f"""You are a smart pantry assistant for a Kenyan cooking app. The user sent an image showing their food/ingredients.

Your job: extract ALL food ingredients visible in the image. Be thorough — do not skip anything.

Image type:
- "receipt" = shopping receipt, till slip, or written shopping list
- "fridge" = fridge, freezer, pantry shelf, spice drawer, kitchen counter with food, ANY place where food/ingredients are stored or displayed
- "other" = clearly not food related

Known ingredients in our database: {known_str}

Extraction rules:
1. Extract EVERY food item visible — spices, condiments, proteins, vegetables, grains, oils, flours, sauces, dairy
2. Pay SPECIAL attention to:
   - Small fruits and berries: strawberries, blueberries, raspberries, grapes — look carefully even if small or partially visible
   - Fruits in bowls, bags, or containers — identify each fruit individually
   - Items in packaging — read the label if visible, otherwise describe what's inside
   - Partially hidden items — if you can identify it, include it
3. Match each item to the closest name in the database
4. If item not exactly in database, include your best descriptive name anyway
5. Ignore toiletries, cleaning products, non-food items
6. When in doubt about a food item, INCLUDE it rather than skip it

Respond ONLY in valid JSON:
{{"image_type": "receipt" | "fridge" | "other", "ingredients_found": ["ingredient1", "ingredient2", ...]}}"""

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 500,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": image_b64}},
                        {"type": "text", "text": prompt}
                    ]
                }]
            },
            timeout=20,
        )
        api_response = resp.json()
        log.info(f"📸 Claude API response keys: {list(api_response.keys())}")
        if "content" not in api_response:
            error_msg = api_response.get("error", {}).get("message", "")
            log.warning(f"📸 Claude API error: {api_response}")
            if "credit" in error_msg.lower() or "balance" in error_msg.lower():
                return {"ingredients_found": [], "image_type": "no_credits"}
            return {"ingredients_found": [], "image_type": "other"}
        text = api_response["content"][0]["text"].strip()
        log.info(f"📸 Claude raw response: {text[:500]}")
        text = re.sub(r"```json|```", "", text).strip()
        result = json.loads(text)
        log.info(f"📸 Photo analysis result: {result}")
        return result
    except Exception as e:
        err = str(e).lower()
        if "credit" in err or "billing" in err or "balance" in err:
            log.warning("Anthropic credits exhausted - photo analysis unavailable")
        else:
            log.warning(f"Photo analysis failed: {e}")
        return {"ingredients_found": [], "image_type": "other"}


def handle_photo(media_files: list[dict], user: dict) -> str:
    """
    Analyse one or more photos and merge all found ingredients.
    media_files: [{"url": "...", "type": "image/jpeg"}, ...]
    """
    name = user.get("full_name", "Friend")
    user_id = user["id"]
    lang = user.get("language", "en")
    sw = lang == "sw"

    if not ANTHROPIC_API_KEY:
        if sw:
            return "📸 Naona picha yako, lakini nahitaji ufunguo wa AI kuisoma.\n\nKwa sasa, niambie tu una nini:\n_Nina nyanya, mayai, maziwa_"
        return "📸 I can see your photo, but I need an AI key to analyse it.\n\nFor now, just tell me what you have:\n_I have tomatoes, eggs, milk_"

    all_ingredients = get_all_ingredient_names()
    all_found = []
    no_credits = False
    failed_count = 0
    image_types = []

    for idx, media in enumerate(media_files):
        log.info(f"📸 Processing photo {idx + 1}/{len(media_files)}")
        image_b64 = fetch_image_as_base64(media["url"], media["type"])
        if not image_b64:
            failed_count += 1
            continue

        result = analyse_photo_with_claude(image_b64, media["type"], all_ingredients)
        image_type = result.get("image_type", "other")
        found = result.get("ingredients_found", [])

        if image_type == "no_credits":
            no_credits = True
            break

        image_types.append(image_type)
        log.info(f"📸 Photo {idx + 1}: type={image_type} | found={found}")
        all_found.extend(found)

    if no_credits:
        if sw:
            return "📸 Uchanganuzi wa picha haufanyi kazi kwa sasa.\n\nBado unaweza kuongeza viungo kwa kuandika:\n_'Nina nyanya, mayai na kuku'_"
        return "📸 Photo scanning is temporarily unavailable.\n\nYou can still add ingredients by typing:\n_'I have tomatoes, eggs and chicken'_"

    if failed_count == len(media_files):
        if sw:
            return "😕 Sikuweza kupakua picha zako. Tafadhali jaribu tena!"
        return "😕 I couldn't download your photos. Please try again or tell me what you have in text!"

    # Deduplicate while preserving order
    seen = set()
    unique_found = []
    for item in all_found:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            unique_found.append(item)

    if not unique_found:
        if sw:
            return (
                f"🤔 Sikuona viungo vyovyote kwenye picha hizo, {name}.\n\n"
                "Jaribu kutuma:\n"
                "📸 Picha ya friji/pantry yako\n"
                "🧾 Picha ya risiti yako\n\n"
                "Au andika tu: _Nina nyanya, mayai, vitunguu saumu_"
            )
        return (
            f"🤔 I couldn't spot any ingredients in those photos, {name}.\n\n"
            "Try sending:\n"
            "📸 A clearer photo of your fridge or pantry\n"
            "🧾 A photo of your shopping receipt\n\n"
            "Or just type: _I have tomatoes, eggs, garlic_"
        )

    has_receipt = "receipt" in image_types

    # ── RECEIPT SCAN FLOW ──────────────────────────────────────────────────────
    if has_receipt:
        return _handle_receipt_scan(user, unique_found, sw)

    # ── FRIDGE / PANTRY PHOTO FLOW (unchanged) ─────────────────────────────────
    update_user(user_id, {"pending_photo_ingredients": json.dumps(unique_found)})

    photo_count = len(media_files)
    if photo_count == 1:
        if sw:
            header = "🧊 *Nimechunguza friji/pantry yako!*"
        else:
            header = "🧊 *I analysed your fridge/pantry!*"
    else:
        if sw:
            header = f"📸 *Nimechunguza picha {photo_count} zako!*"
        else:
            header = f"📸 *I analysed all {photo_count} photos!*"

    if sw:
        count_line = f"Nimepata viungo {len(unique_found)}:"
        confirm_lines = [
            "",
            "Niziongeze zote kwenye pantry yako?", "",
            "✅ Andika *ndiyo* kuziongeza zote",
            "❌ Andika *hapana* kufuta",
            "✏️ Au sema unataka kuruka: _ndiyo lakini ruka maziwa_",
        ]
    else:
        count_line = f"Found {len(unique_found)} ingredient(s):"
        confirm_lines = [
            "",
            "Shall I add all of these to your pantry?", "",
            "✅ Reply *yes* to add them all",
            "❌ Reply *no* to cancel",
            "✏️ Or say what to skip: _yes but skip the milk_",
        ]

    lines = [header, count_line, ""]
    lines += [f"  • {i}" for i in unique_found]
    lines += confirm_lines
    return "\n".join(lines)


def _handle_receipt_scan(user: dict, receipt_items: list[str], sw: bool) -> str:
    """
    Match receipt items against pending shopping list items.
    - Matched items  → auto-tick as 'bought' + add to pantry
    - List items NOT on receipt → present to user (bought elsewhere / skip / carry forward)
    - Extra receipt items not on list → ask user if they want to add all/some to pantry
    """
    user_id = user["id"]

    def normalise(s: str) -> str:
        return re.sub(r"[^a-z0-9]", "", s.lower())

    # Fetch pending shopping list
    pending = get_shopping_list_items(user_id, status="pending")
    receipt_norm = {normalise(r): r for r in receipt_items}

    matched_ids: list[str] = []
    matched_names: list[str] = []
    unmatched_names: list[str] = []

    for item in pending:
        iname = item["ingredient_name"]
        inorm = normalise(iname)
        found = any(inorm in rnorm or rnorm in inorm for rnorm in receipt_norm)
        if found:
            matched_ids.append(item["id"])
            matched_names.append(iname)
        else:
            unmatched_names.append(iname)

    # Find extra receipt items not on list at all
    list_norm_set = {normalise(n) for n in [i["ingredient_name"] for i in pending]}
    extra_items: list[str] = [
        rraw for rnorm, rraw in receipt_norm.items()
        if not any(rnorm in ln or ln in rnorm for ln in list_norm_set)
    ]

    # Auto-tick matched items as bought and add to pantry
    if matched_ids:
        try:
            supabase.table("shopping_list_items").update({"status": "bought"}).in_(
                "id", matched_ids
            ).execute()
        except Exception as e:
            log.error(f"Receipt scan: failed to tick matched items: {e}")
        add_ingredients_by_name(user_id, matched_names)

    # Build reply
    lines: list[str] = []
    if sw:
        lines.append("🧾 *Nimesoma risiti yako!*\n")
        if matched_names:
            lines.append(f"✅ *Imenunuliwa ({len(matched_names)}) — imeongezwa kwenye pantry:*")
            lines += [f"  • {n}" for n in matched_names]
            lines.append("")
    else:
        lines.append("🧾 *Got your receipt!*\n")
        if matched_names:
            lines.append(f"✅ *Bought ({len(matched_names)}) — added to your pantry:*")
            lines += [f"  • {n}" for n in matched_names]
            lines.append("")

    # Items on list not found on receipt
    if unmatched_names:
        if sw:
            lines.append(f"❓ *Vitu {len(unmatched_names)} vya orodha visivyoonekana kwenye risiti:*")
            lines += [f"  {i + 1}. {n}" for i, n in enumerate(unmatched_names)]
            lines.append("")
            lines.append("Kwa kila kitu, jibu:")
            lines.append("▶️ *imenunuliwa* — niongeze kwenye pantry")
            lines.append("⏭️ *ruka* — toa kwenye orodha")
            lines.append("📋 *beba* — acha kwenye orodha kwa wiki ijayo")
            lines.append("Au haraka: _ruka 1,3 beba 2_")
        else:
            lines.append(f"❓ *{len(unmatched_names)} item(s) on your list not found on the receipt:*")
            lines += [f"  {i + 1}. {n}" for i, n in enumerate(unmatched_names)]
            lines.append("")
            lines.append("For each, reply:")
            lines.append("▶️ *bought* — add to pantry anyway")
            lines.append("⏭️ *skip* — remove from list")
            lines.append("📋 *carry* — keep on list for next shop")
            lines.append("Or shorthand: _skip 1,3 carry 2_")
        update_user(user_id, {"pending_receipt_unmatched": json.dumps(unmatched_names)})

    # Extra receipt items not on list
    if extra_items:
        lines.append("")
        if sw:
            lines.append(f"🛍️ *Vitu {len(extra_items)} kwenye risiti, si kwenye orodha yako:*")
            lines += [f"  {i + 1}. {n}" for i, n in enumerate(extra_items)]
            lines.append("")
            lines.append("Niziongeze kwenye pantry?\n"
                         "✅ *zote* — ongeza zote\n"
                         "🔢 Nambari: _1,3_ — ongeza zilizochaguliwa\n"
                         "❌ *hapana* — ruka")
        else:
            lines.append(f"🛍️ *{len(extra_items)} extra item(s) on the receipt not on your list:*")
            lines += [f"  {i + 1}. {n}" for i, n in enumerate(extra_items)]
            lines.append("")
            lines.append("Want to add any to your pantry?\n"
                         "✅ *all* — add everything\n"
                         "🔢 Numbers: _1,3_ — add selected ones\n"
                         "❌ *no* — skip them all")
        update_user(user_id, {"pending_receipt_extras": json.dumps(extra_items)})

    if not unmatched_names and not extra_items:
        if sw:
            lines.append("🎉 Orodha yako yote imenunuliwa! Pantry imesasishwa.")
        else:
            lines.append("🎉 Your whole shopping list was on the receipt — pantry updated!")

    return "\n".join(lines)


def add_ingredients_by_name(user_id: str, ingredient_names: list[str]) -> None:
    """Add ingredient name strings to the user's pantry (best-effort name match)."""
    if not ingredient_names:
        return
    all_db = get_all_ingredient_names()
    db_norm = {re.sub(r"[^a-z0-9]", "", n.lower()): n for n in all_db}

    for raw in ingredient_names:
        rnorm = re.sub(r"[^a-z0-9]", "", raw.lower())
        matched = db_norm.get(rnorm)
        if not matched:
            for dnorm, dname in db_norm.items():
                if rnorm in dnorm or dnorm in rnorm:
                    matched = dname
                    break
        db_name = matched or raw

        try:
            existing = supabase.table("pantry_items").select("id").eq(
                "user_id", user_id
            ).ilike("ingredient_name", db_name).execute()
            if existing.data:
                supabase.table("pantry_items").update({
                    "updated_at": "now()"
                }).eq("id", existing.data[0]["id"]).execute()
            else:
                supabase.table("pantry_items").insert({
                    "user_id": user_id,
                    "ingredient_name": db_name,
                    "quantity": 1,
                    "unit": "unit",
                    "expiry_days": 7,
                }).execute()
        except Exception as e:
            log.error(f"add_ingredients_by_name failed for '{db_name}': {e}")


# ── Menu helpers ───────────────────────────────────────────────────────────────

def main_menu(name: str, lang: str = "en") -> str:
    return t("main_menu", lang, name=name)


def pantry_menu(name: str, lang: str = "en") -> str:
    return t("pantry_menu", lang, name=name)


def profile_menu(name: str, lang: str = "en") -> str:
    return t("profile_menu", lang, name=name)


def cooking_followup(recipe_name: str, lang: str = "en") -> str:
    return t("cooking_followup", lang, recipe_name=recipe_name)


def send_message(to: str, text: str):
    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN:
        return
    try:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"
        requests.post(
            url,
            auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN),
            data={"From": TWILIO_FROM, "To": to, "Body": text},
            timeout=10,
        )
    except Exception as e:
        log.warning(f"send_message failed: {e}")


# ── Webhook ────────────────────────────────────────────────────────────────────

@app.route("/whatsapp", methods=["POST"])
def whatsapp():
    validate_twilio_signature(request)

    body = sanitise_input(request.values.get("Body", ""))
    from_number = request.values.get("From", "").strip()
    profile_name = sanitise_input(request.values.get("ProfileName", ""))
    num_media = int(request.values.get("NumMedia", "0"))

    # Collect all media files (Twilio supports up to 10 per message)
    media_files = []
    for i in range(min(num_media, 10)):
        url = request.values.get(f"MediaUrl{i}", "").strip()
        mtype = request.values.get(f"MediaContentType{i}", "").strip()
        if url and mtype.startswith("image/"):
            media_files.append({"url": url, "type": mtype})

    log.info(f"📩 From={from_number} | Body={body!r} | Media={num_media} | Images={len(media_files)}")

    response = MessagingResponse()
    msg_obj = response.message()

    if not from_number:
        return str(response)

    if is_rate_limited(from_number):
        log.warning(f"🚨 Rate limit exceeded for {from_number}")
        msg_obj.body("⏳ You're sending messages too fast. Please wait a moment and try again.")
        return str(response)

    user = get_or_create_user(from_number, profile_name)
    if not user:
        msg_obj.body("⚠️ Could not find or create your account. Please try again.")
        return str(response)

    user_id = user["id"]
    log_message(user_id, "inbound", body or f"[{len(media_files)} photo(s)]")

    # Block check
    if user.get("is_blocked"):
        msg_obj.body("⛔ Your account has been suspended for violating our terms of service.")
        return str(response)

    # Abuse filter on text messages
    if body and is_abusive(body):
        strikes = (user.get("abuse_strikes") or 0) + 1
        update_user(user_id, {"abuse_strikes": strikes})
        log.warning(f"⚠️ Abusive message from {from_number} (strike {strikes})")
        if strikes >= 3:
            block_user(user_id, "repeated abusive messages")
            msg_obj.body("⛔ Your account has been suspended due to repeated violations of our Terms & Conditions.")
        else:
            remaining = 3 - strikes
            warn = "1 more violation" if remaining == 1 else f"{remaining} more violations"
            msg_obj.body(
                f"⚠️ That message contained inappropriate content.\n\n"
                f"Please keep conversations respectful. "
                f"{warn} will result in a permanent ban."
            )
        return str(response)

    if media_files:
        if not user.get("onboarding_complete"):
            reply = "👋 Please finish setting up your profile first! Reply *hi* to continue."
        else:
            allowed, limit_msg = check_limit(user, "photo_scans")
            if not allowed:
                reply = limit_msg
            else:
                increment_usage(user_id, "photo_scans")
                reply = handle_photo(media_files, user)
        msg_obj.body(reply)
        log_message(user_id, "outbound", reply)
        return str(response)

    if not body:
        return str(response)

    if not user.get("onboarding_complete"):
        reply, _ = handle_onboarding(user, body)
    else:
        reply = route(body, user)
        # handle_reentry may signal to fall back to onboarding for mid-setup users
        if reply is None:
            reply, _ = handle_onboarding(user, body)

    msg_obj.body(reply)
    log_message(user_id, "outbound", reply)
    log.info(f"✅ Replied to {from_number}")

    return str(response)


# ── M-Pesa STK Push ────────────────────────────────────────────────────────────

MPESA_ENV         = os.environ.get("MPESA_ENV", "sandbox")
MPESA_CONSUMER_KEY    = os.environ.get("MPESA_CONSUMER_KEY", "")
MPESA_CONSUMER_SECRET = os.environ.get("MPESA_CONSUMER_SECRET", "")
MPESA_SHORTCODE   = os.environ.get("MPESA_SHORTCODE", "174379")
MPESA_PASSKEY     = os.environ.get("MPESA_PASSKEY", "")
MPESA_CALLBACK_URL = os.environ.get("MPESA_CALLBACK_URL", "")  # e.g. https://yourapp.up.railway.app/mpesa/callback
PREMIUM_AMOUNT    = 299  # Ksh

MPESA_BASE = "https://sandbox.safaricom.co.ke" if MPESA_ENV == "sandbox" else "https://api.safaricom.co.ke"


def mpesa_get_token() -> str | None:
    """Get OAuth token from Daraja."""
    try:
        resp = requests.get(
            f"{MPESA_BASE}/oauth/v1/generate?grant_type=client_credentials",
            auth=(MPESA_CONSUMER_KEY, MPESA_CONSUMER_SECRET),
            timeout=10,
        )
        return resp.json().get("access_token")
    except Exception as e:
        log.warning(f"M-Pesa token error: {e}")
        return None


def mpesa_stk_push(phone: str, user_id: str, amount: int = PREMIUM_AMOUNT) -> dict:
    """
    Trigger STK push to the user's phone.
    phone: whatsapp number like whatsapp:+254712345678  — we strip to 254...
    Returns {"success": bool, "checkout_id": str, "error": str}
    """
    # Normalise phone: strip whatsapp: prefix, leading +, ensure starts with 254
    raw = phone.replace("whatsapp:", "").replace("+", "").strip()
    if raw.startswith("0"):
        raw = "254" + raw[1:]
    if not raw.startswith("254"):
        raw = "254" + raw

    token = mpesa_get_token()
    if not token:
        return {"success": False, "error": "Could not authenticate with M-Pesa"}

    import base64 as _b64
    from datetime import datetime as _dt
    timestamp = _dt.now().strftime("%Y%m%d%H%M%S")
    password = _b64.b64encode(
        f"{MPESA_SHORTCODE}{MPESA_PASSKEY}{timestamp}".encode()
    ).decode()

    payload = {
        "BusinessShortCode": MPESA_SHORTCODE,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": amount,
        "PartyA": raw,
        "PartyB": MPESA_SHORTCODE,
        "PhoneNumber": raw,
        "CallBackURL": MPESA_CALLBACK_URL,
        "AccountReference": f"TUNAPIKA-{user_id[:8].upper()}",
        "TransactionDesc": f"Tunapika Premium {PREMIUM_PRICE}",
    }

    try:
        resp = requests.post(
            f"{MPESA_BASE}/mpesa/stkpush/v1/processrequest",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15,
        )
        data = resp.json()
        log.info(f"💳 STK push response: {data}")
        if data.get("ResponseCode") == "0":
            checkout_id = data.get("CheckoutRequestID", "")
            # Store pending payment in DB so callback can find the user
            try:
                supabase.table("mpesa_payments").insert({
                    "user_id": user_id,
                    "checkout_request_id": checkout_id,
                    "phone": raw,
                    "amount": amount,
                    "status": "pending",
                }).execute()
            except Exception as e:
                log.warning(f"mpesa_payments insert failed: {e}")
            return {"success": True, "checkout_id": checkout_id}
        return {"success": False, "error": data.get("errorMessage") or data.get("ResponseDescription", "Unknown error")}
    except Exception as e:
        log.warning(f"STK push error: {e}")
        return {"success": False, "error": str(e)}


def mpesa_query_payment(checkout_id: str) -> bool:
    """
    Independently verify a payment with Daraja's STK query API.
    Returns True only if Daraja confirms ResultCode == '0'.
    This prevents fake/replayed callbacks from upgrading users.
    """
    token = mpesa_get_token()
    if not token:
        log.warning("💳 STK query: could not get token — denying upgrade")
        return False

    import base64 as _b64
    from datetime import datetime as _dt
    timestamp = _dt.now().strftime("%Y%m%d%H%M%S")
    password = _b64.b64encode(
        f"{MPESA_SHORTCODE}{MPESA_PASSKEY}{timestamp}".encode()
    ).decode()

    payload = {
        "BusinessShortCode": MPESA_SHORTCODE,
        "Password": password,
        "Timestamp": timestamp,
        "CheckoutRequestID": checkout_id,
    }
    try:
        resp = requests.post(
            f"{MPESA_BASE}/mpesa/stkpush/v1/query",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15,
        )
        data = resp.json()
        log.info(f"💳 STK query response: {data}")
        result = str(data.get("ResultCode", "-1"))
        return result == "0"
    except Exception as e:
        log.error(f"💳 STK query error: {e}")
        return False


@app.route("/mpesa/callback", methods=["POST"])
def mpesa_callback():
    """Daraja calls this after user pays (or declines/times out)."""
    try:
        data = request.get_json(force=True) or {}
        log.info(f"💳 M-Pesa callback: {json.dumps(data)[:500]}")

        stk = data.get("Body", {}).get("stkCallback", {})
        result_code = stk.get("ResultCode")
        checkout_id = stk.get("CheckoutRequestID", "")

        # Find the pending payment
        res = supabase.table("mpesa_payments").select("*").eq("checkout_request_id", checkout_id).execute()
        if not res.data:
            log.warning(f"💳 No payment record for checkout {checkout_id}")
            return {"ResultCode": 0, "ResultDesc": "Accepted"}

        payment = res.data[0]
        user_id = payment["user_id"]

        if result_code == 0:
            # Callback says success — independently verify with Daraja before upgrading
            verified = mpesa_query_payment(checkout_id)
            if not verified:
                log.warning(f"💳 STK query did NOT confirm payment for {checkout_id} — not upgrading")
                supabase.table("mpesa_payments").update({
                    "status": "failed",
                }).eq("checkout_request_id", checkout_id).execute()
                user_res = supabase.table("users").select("whatsapp_number, language").eq("id", user_id).execute()
                if user_res.data:
                    u = user_res.data[0]
                    lang = u.get("language", "en")
                    msg = ("😕 Malipo hayakuthibitishwa. Tafadhali jaribu tena au wasiliana na msaada."
                           if lang == "sw" else
                           "😕 Payment could not be verified. Please try again or contact support.")
                    send_message(u["whatsapp_number"], msg)
                return {"ResultCode": 0, "ResultDesc": "Accepted"}

            # Daraja confirmed payment ✅ — upgrade user
            from datetime import datetime as _dt, timezone as _tz, timedelta as _td
            expires = (_dt.now(_tz.utc) + _td(days=30)).isoformat()
            update_user(user_id, {
                "tier": "premium",
                "premium_expires_at": expires,
            })
            supabase.table("mpesa_payments").update({
                "status": "success",
            }).eq("checkout_request_id", checkout_id).execute()
            log.info(f"💳 ✅ Premium activated for user {user_id}")

            # Send WhatsApp confirmation
            user_res = supabase.table("users").select("whatsapp_number, full_name, language").eq("id", user_id).execute()
            if user_res.data:
                u = user_res.data[0]
                lang = u.get("language", "en")
                uname = u.get("full_name", "Friend")
                if lang == "sw":
                    msg = (
                        f"🎉 *Umefanikiwa, {uname}!*\n\n"
                        f"Malipo ya Ksh {PREMIUM_AMOUNT} yamepokelewa.\n"
                        "Sasa una *Tunapika Premium* kwa mwezi mmoja! ⭐\n\n"
                        "✅ Mapendekezo yasio na kikomo\n"
                        "✅ Uchanganuzi wa picha\n"
                        "✅ Mpango wa chakula wa wiki\n"
                        "✅ Muhtasari wa lishe\n\n"
                        "Andika *cook* tuanze! 🍳"
                    )
                else:
                    msg = (
                        f"🎉 *You're Premium, {uname}!*\n\n"
                        f"Payment of Ksh {PREMIUM_AMOUNT} received.\n"
                        "You now have *Tunapika Premium* for 30 days! ⭐\n\n"
                        "✅ Unlimited recipe suggestions\n"
                        "✅ Unlimited photo scanning\n"
                        "✅ Weekly meal plans\n"
                        "✅ Nutrition summaries\n\n"
                        "Type *cook* and let's get cooking! 🍳"
                    )
                send_message(u["whatsapp_number"], msg)
        else:
            # Payment failed or cancelled
            supabase.table("mpesa_payments").update({
                "status": "failed",
            }).eq("checkout_request_id", checkout_id).execute()
            log.info(f"💳 Payment failed/cancelled for user {user_id} — code {result_code}")

            user_res = supabase.table("users").select("whatsapp_number, language").eq("id", user_id).execute()
            if user_res.data:
                u = user_res.data[0]
                lang = u.get("language", "en")
                if lang == "sw":
                    msg = "😕 Malipo hayakukamilika. Andika *premium* kujaribu tena."
                else:
                    msg = "😕 Payment was not completed. Type *premium* to try again."
                send_message(u["whatsapp_number"], msg)

    except Exception as e:
        log.error(f"M-Pesa callback error: {e}")

    return {"ResultCode": 0, "ResultDesc": "Accepted"}


# ── Health & debug ─────────────────────────────────────────────────────────────

# ── Notification helpers ───────────────────────────────────────────────────────

def send_whatsapp_notification(to_phone: str, body: str):
    try:
        from twilio.rest import Client as TwilioClient
        client = TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        client.messages.create(
            from_=TWILIO_FROM,
            to=f"whatsapp:{to_phone}" if not to_phone.startswith("whatsapp:") else to_phone,
            body=body,
        )
        log.info(f"📲 Notification sent to {to_phone}")
    except Exception as e:
        log.error(f"📲 Notification failed for {to_phone}: {e}")


# ── UPGRADE / PAYMENT FLOW ────────────────────────────────────────────────────

PREMIUM_PRICE = 299          # Ksh
PREMIUM_DAYS  = 30
DARAJA_ENV    = os.environ.get("DARAJA_ENV", "sandbox")  # 'sandbox' or 'production'

DARAJA_BASE = (
    "https://sandbox.safaricom.co.ke"
    if DARAJA_ENV == "sandbox"
    else "https://api.safaricom.co.ke"
)
DARAJA_CONSUMER_KEY    = os.environ.get("DARAJA_CONSUMER_KEY", "")
DARAJA_CONSUMER_SECRET = os.environ.get("DARAJA_CONSUMER_SECRET", "")
DARAJA_SHORTCODE       = os.environ.get("DARAJA_SHORTCODE", "")       # paybill / till
DARAJA_PASSKEY         = os.environ.get("DARAJA_PASSKEY", "")
DARAJA_CALLBACK_URL    = os.environ.get("DARAJA_CALLBACK_URL", "")    # your /mpesa-callback URL
MANUAL_PAYBILL         = os.environ.get("MANUAL_PAYBILL", "")         # fallback till/paybill


def _daraja_access_token() -> str | None:
    """Fetch a fresh OAuth token from Daraja."""
    try:
        r = requests.get(
            f"{DARAJA_BASE}/oauth/v1/generate?grant_type=client_credentials",
            auth=(DARAJA_CONSUMER_KEY, DARAJA_CONSUMER_SECRET),
            timeout=10,
        )
        return r.json().get("access_token")
    except Exception as e:
        log.error(f"Daraja token error: {e}")
        return None


def _daraja_stk_push(phone: str, amount: int, account_ref: str, description: str) -> dict:
    """Initiate M-Pesa STK push. Returns Daraja response dict."""
    import base64
    token = _daraja_access_token()
    if not token:
        return {"error": "token_failed"}

    from datetime import datetime as _dt
    timestamp = _dt.now().strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(
        f"{DARAJA_SHORTCODE}{DARAJA_PASSKEY}{timestamp}".encode()
    ).decode()

    # Normalise phone: 07xx → 2547xx
    phone_clean = re.sub(r"\D", "", phone)
    if phone_clean.startswith("0"):
        phone_clean = "254" + phone_clean[1:]
    elif phone_clean.startswith("+"):
        phone_clean = phone_clean[1:]

    payload = {
        "BusinessShortCode": DARAJA_SHORTCODE,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": amount,
        "PartyA": phone_clean,
        "PartyB": DARAJA_SHORTCODE,
        "PhoneNumber": phone_clean,
        "CallBackURL": DARAJA_CALLBACK_URL,
        "AccountReference": account_ref,
        "TransactionDesc": description,
    }
    try:
        r = requests.post(
            f"{DARAJA_BASE}/mpesa/stkpush/v1/processrequest",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=15,
        )
        return r.json()
    except Exception as e:
        log.error(f"STK push error: {e}")
        return {"error": str(e)}


def _create_payment_record(user_id: str, method: str = "mpesa",
                           checkout_id: str = None) -> str:
    """Insert a pending payment row; returns the payment id."""
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    now = _dt.now(_tz.utc)
    row = {
        "user_id": user_id,
        "amount": PREMIUM_PRICE,
        "method": method,
        "status": "pending",
        "plan": "premium_monthly",
        "period_start": now.isoformat(),
        "period_end": (now + _td(days=PREMIUM_DAYS)).isoformat(),
    }
    if checkout_id:
        row["mpesa_checkout_request_id"] = checkout_id
    res = supabase.table("payments").insert(row).execute()
    payment_id = res.data[0]["id"]
    # Tag user with pending payment
    update_user(user_id, {"pending_payment_id": payment_id})
    return payment_id


def _confirm_payment(payment_id: str, user_id: str,
                     receipt: str = None, method: str = "mpesa") -> None:
    """Flip payment to confirmed + upgrade user tier + set expiry."""
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    now = _dt.now(_tz.utc)
    expiry = now + _td(days=PREMIUM_DAYS)

    update_data: dict = {
        "status": "confirmed",
        "confirmed_at": now.isoformat(),
    }
    if receipt:
        if method == "mpesa":
            update_data["mpesa_receipt_number"] = receipt
        else:
            update_data["manual_code"] = receipt

    supabase.table("payments").update(update_data).eq("id", payment_id).execute()
    update_user(user_id, {
        "tier": "premium",
        "premium_expires_at": expiry.isoformat(),
        "pending_payment_id": None,
    })


def handle_upgrade_command(user: dict) -> str:
    """Show the upgrade offer when user types 'upgrade'."""
    sw = user.get("language") == "sw"
    tier = user.get("tier", "free")
    name = user.get("name", "").split()[0] or ("Wewe" if sw else "You")

    if tier == "premium":
        exp = user.get("premium_expires_at", "")
        try:
            from datetime import datetime as _dt, timezone as _tz
            exp_date = _dt.fromisoformat(exp.replace("Z", "+00:00")).strftime("%d %b %Y")
        except Exception:
            exp_date = "unknown"
        if sw:
            return (
                f"⭐ *{name}, tayari una Premium!*\n"
                f"Inaisha: *{exp_date}*\n\n"
                "Andika *renew* siku 25 au baada ya hiyo kuendelea."
            )
        return (
            f"⭐ *{name}, you're already on Premium!*\n"
            f"Expires: *{exp_date}*\n\n"
            "Type *renew* from day 25 onwards to continue."
        )

    if sw:
        return (
            f"🌟 *Tunapika Premium — Ksh {PREMIUM_PRICE}/mwezi*\n\n"
            "Unapata nini:\n"
            "✅ Orodha ya ununuzi iliyopimwa kwa idadi yoyote ya watu\n"
            "✅ Ratiba ya kupika mapema na maelekezo ya kuhifadhi\n"
            "✅ Menyu ya AI kwa karamu na hafla\n"
            "✅ Mapendekezo ya mapishi ya hali ya juu\n"
            "✅ Usaidizi wa kipaumbele\n\n"
            "💳 *Lipa kwa M-Pesa:*\n"
            "1️⃣ Andika *lipa* — tutakutumia STK push kwenye simu yako\n"
            "2️⃣ Au andika *lipa manually* ili upate nambari ya kulipa mwenyewe"
        )
    return (
        f"🌟 *Tunapika Premium — Ksh {PREMIUM_PRICE}/month*\n\n"
        "What you get:\n"
        "✅ Scaled shopping lists for any number of guests\n"
        "✅ Cook-ahead schedules with storage instructions\n"
        "✅ AI menu generation for parties & events\n"
        "✅ Advanced recipe suggestions\n"
        "✅ Priority support\n\n"
        "💳 *Pay via M-Pesa:*\n"
        "1️⃣ Type *pay* — we'll send an STK push to your phone\n"
        "2️⃣ Or type *pay manually* to get payment details to pay yourself"
    )


def handle_pay_command(user: dict) -> str:
    """Initiate STK push payment."""
    sw = user.get("language") == "sw"
    user_id = user["id"]
    phone = user.get("phone_number", "")

    if not phone:
        return ("😕 Simu yako haijahifadhiwa. Wasiliana nasi kupitia *msaada*." if sw
                else "😕 Your phone number isn't on file. Contact us via *help*.")

    if not all([DARAJA_CONSUMER_KEY, DARAJA_CONSUMER_SECRET, DARAJA_SHORTCODE, DARAJA_PASSKEY]):
        # Daraja not configured — fall through to manual
        return handle_pay_manual_command(user)

    if sw:
        waiting = (
            "📲 *Inatuma STK push...*\n"
            "Angalia simu yako — ingiza PIN yako ya M-Pesa kukamilisha malipo ya Ksh 299."
        )
    else:
        waiting = (
            "📲 *Sending STK push...*\n"
            "Check your phone — enter your M-Pesa PIN to complete the Ksh 299 payment."
        )

    daraja_resp = _daraja_stk_push(
        phone=phone,
        amount=PREMIUM_PRICE,
        account_ref="TunaPika",
        description="TunaPika Premium 1 month",
    )

    checkout_id = daraja_resp.get("CheckoutRequestID")
    response_code = daraja_resp.get("ResponseCode", "1")

    if response_code == "0" and checkout_id:
        try:
            _create_payment_record(user_id, method="mpesa", checkout_id=checkout_id)
        except Exception as e:
            log.error(f"payment record create failed: {e}")
        return waiting
    else:
        # STK failed — offer manual fallback
        log.warning(f"STK push failed for {user_id}: {daraja_resp}")
        fallback = handle_pay_manual_command(user)
        if sw:
            return f"😕 STK haikufanikiwa. Lipa mwenyewe:\n\n{fallback}"
        return f"😕 STK push failed. Pay manually instead:\n\n{fallback}"


def handle_pay_manual_command(user: dict) -> str:
    """Show manual payment instructions."""
    sw = user.get("language") == "sw"
    user_id = user["id"]
    paybill = MANUAL_PAYBILL or DARAJA_SHORTCODE or "XXXXXXX"

    try:
        _create_payment_record(user_id, method="manual")
    except Exception as e:
        log.error(f"manual payment record failed: {e}")

    if sw:
        return (
            f"💳 *Lipa kwa M-Pesa (mwenyewe)*\n\n"
            f"Nenda: M-Pesa → Lipa Bili → Paybill\n"
            f"Nambari ya biashara: *{paybill}*\n"
            f"Nambari ya akaunti: *TunaPika*\n"
            f"Kiasi: *Ksh {PREMIUM_PRICE}*\n\n"
            "Baada ya kulipa, tuma nambari yako ya uthibitisho wa M-Pesa hapa.\n"
            "_(mfano: QHX2K9ABC1)_"
        )
    return (
        f"💳 *Pay via M-Pesa (manual)*\n\n"
        f"Go to: M-Pesa → Pay Bill → Business Number\n"
        f"Business no: *{paybill}*\n"
        f"Account no: *TunaPika*\n"
        f"Amount: *Ksh {PREMIUM_PRICE}*\n\n"
        "Once paid, send your M-Pesa confirmation code here.\n"
        "_(e.g. QHX2K9ABC1)_"
    )


def handle_mpesa_code(user: dict, code: str) -> str:
    """User sent an M-Pesa confirmation code — verify and upgrade."""
    sw = user.get("language") == "sw"
    user_id = user["id"]
    name = user.get("name", "").split()[0] or ("Rafiki" if sw else "Friend")

    # Find their pending payment
    try:
        res = supabase.table("payments").select("*").eq(
            "user_id", user_id
        ).eq("status", "pending").order("created_at", desc=True).limit(1).execute()
        payment = res.data[0] if res.data else None
    except Exception as e:
        log.error(f"payment lookup failed: {e}")
        payment = None

    if not payment:
        # No pending payment — create one retrospectively
        try:
            pay_id = _create_payment_record(user_id, method="manual")
        except Exception as e:
            log.error(f"retro payment record failed: {e}")
            pay_id = None
    else:
        pay_id = payment["id"]

    if pay_id:
        try:
            _confirm_payment(pay_id, user_id, receipt=code, method="manual")
        except Exception as e:
            log.error(f"confirm payment failed: {e}")
            return ("😕 Hitilafu ya mfumo. Wasiliana nasi." if sw
                    else "😕 System error. Contact us for help.")

    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    expiry = (_dt.now(_tz.utc) + _td(days=PREMIUM_DAYS)).strftime("%d %b %Y")

    if sw:
        return (
            f"🎉 *Hongera {name}! Uko Premium sasa!*\n\n"
            f"✅ Nambari ya M-Pesa: *{code}*\n"
            f"📅 Inaisha: *{expiry}*\n\n"
            "Unaweza sasa:\n"
            "🛒 Orodha ya ununuzi iliyopimwa — andika *hosting shopping list*\n"
            "📋 Ratiba ya kupika mapema — andika *cook ahead schedule*\n"
            "🤖 Menyu ya AI — andika *ninataka kupanga karamu*\n\n"
            "_Utakumbushwa siku 5 kabla ya mwisho wa mwezi wako._"
        )
    return (
        f"🎉 *Welcome to Premium, {name}!*\n\n"
        f"✅ M-Pesa code: *{code}*\n"
        f"📅 Expires: *{expiry}*\n\n"
        "You can now:\n"
        "🛒 Scaled shopping lists — type *hosting shopping list*\n"
        "📋 Cook-ahead schedules — type *cook ahead schedule*\n"
        "🤖 AI menu generation — type *I'm hosting*\n\n"
        "_You'll get a reminder 5 days before your month ends._"
    )


def send_premium_expiry_reminders() -> None:
    """Day 25 reminder + day 30 downgrade for premium users."""
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    now = _dt.now(_tz.utc)
    reminder_window_start = now + _td(days=4, hours=23)
    reminder_window_end   = now + _td(days=5, hours=1)
    expiry_window_start   = now - _td(hours=1)
    expiry_window_end     = now + _td(hours=1)

    try:
        users_res = supabase.table("users").select(
            "id, phone_number, name, language, tier, premium_expires_at"
        ).eq("tier", "premium").not_.is_("premium_expires_at", "null").execute()
        premium_users = users_res.data or []
    except Exception as e:
        log.error(f"premium expiry query failed: {e}")
        return

    for u in premium_users:
        try:
            exp = _dt.fromisoformat(str(u["premium_expires_at"]).replace("Z", "+00:00"))
        except Exception:
            continue

        sw = u.get("language") == "sw"
        name = (u.get("name") or "").split()[0] or ("Rafiki" if sw else "Friend")
        phone = u.get("phone_number", "")
        if not phone:
            continue

        # Day-25 reminder
        if reminder_window_start <= exp <= reminder_window_end:
            exp_str = exp.strftime("%d %b %Y")
            if sw:
                msg = (
                    f"⭐ *{name}, Premium yako inaisha tarehe {exp_str}!*\n\n"
                    "Ili uendelee kupata faida za Premium, andika *renew* au *lipa* kuendelea."
                )
            else:
                msg = (
                    f"⭐ *{name}, your Premium expires on {exp_str}!*\n\n"
                    "To keep your Premium benefits, type *renew* or *pay* to continue."
                )
            send_whatsapp_message(phone, msg)

        # Day-30 expiry → downgrade
        elif expiry_window_start <= exp <= expiry_window_end:
            update_user(u["id"], {"tier": "free", "premium_expires_at": None})
            if sw:
                msg = (
                    f"😔 *{name}, Premium yako imeisha.*\n\n"
                    "Umepunguzwa kwa akaunti ya bure. Andika *upgrade* kuendelea na Premium."
                )
            else:
                msg = (
                    f"😔 *{name}, your Premium has expired.*\n\n"
                    "You've been moved back to the free plan. Type *upgrade* to rejoin Premium."
                )
            send_whatsapp_message(phone, msg)


def send_expiry_notifications():
    try:
        rows = supabase.rpc("get_expiry_notifications_due").execute()
        for row in (rows.data or []):
            phone = row["phone"]
            lang = row.get("language", "en")
            items = row.get("item_names", [])
            days_list = row.get("days_until", [])
            user_id = row["user_id"]
            if not items:
                continue
            item_lines = []
            for item, days in zip(items, days_list):
                if days == 0:
                    item_lines.append(f"• {item} — ⚠️ expires TODAY")
                elif days == 1:
                    item_lines.append(f"• {item} — expires tomorrow")
                else:
                    item_lines.append(f"• {item} — expires in {days} days")
            item_str = "\n".join(item_lines)
            # Quick recipe tip using expiring items
            recipe_tip = ""
            try:
                u_res = supabase.table("users").select("*").eq("id", user_id).execute()
                if u_res.data:
                    u = u_res.data[0]
                    pantry = get_household_pantry_names(u)
                    suggestions = find_matching_recipes(pantry, u, max_missing=0)
                    if suggestions:
                        r = suggestions[0]
                        recipe_tip = (
                            f"\n\n🍳 *Quick idea:* {r['name']}\nReply *cook* for the full recipe!"
                            if lang == "en" else
                            f"\n\n🍳 *Wazo:* {r.get('name_sw') or r['name']}\nAndika *cook* kupata mapishi!")
            except Exception:
                pass
            if lang == "sw":
                body = f"⚠️ *Vitu vinavyoisha muda wake:*\n\n{item_str}{recipe_tip}\n\n_Andika *pantry* kuona vitu vyote._"
            else:
                body = f"⚠️ *Expiring soon in your pantry:*\n\n{item_str}{recipe_tip}\n\n_Type *pantry* to see everything._"
            send_whatsapp_notification(phone, body)
            supabase.table("user_notification_prefs").update(
                {"last_sent_at": "now()"}
            ).eq("user_id", user_id).eq("notif_type", "expiry").execute()
    except Exception as e:
        log.error(f"send_expiry_notifications error: {e}")


def send_meal_plan_notifications():
    try:
        rows = supabase.rpc("get_meal_plan_notifications_due").execute()
        for row in (rows.data or []):
            phone, lang, user_id = row["phone"], row.get("language", "en"), row["user_id"]
            u_res = supabase.table("users").select("*").eq("id", user_id).execute()
            if not u_res.data:
                continue
            user = u_res.data[0]
            if user.get("tier") != "premium":
                continue
            pantry = get_household_pantry_names(user)
            plan = generate_meal_plan(user, pantry)
            header = "📅 *Your weekly meal plan!*\n\n" if lang == "en" else "📅 *Mpango wako wa chakula!*\n\n"
            footer = ("\n\nType *shopping list* to prep!" if lang == "en"
                      else "\n\nAndika *orodha ya manunuzi* kupanga ununuzi!")
            send_whatsapp_notification(phone, header + plan + footer)
            supabase.table("user_notification_prefs").update(
                {"last_sent_at": "now()"}
            ).eq("user_id", user_id).eq("notif_type", "meal_plan").execute()
    except Exception as e:
        log.error(f"send_meal_plan_notifications error: {e}")


def send_shopping_nudges():
    try:
        rows = supabase.rpc("get_shopping_nudge_due").execute()
        for row in (rows.data or []):
            phone, lang, user_id = row["phone"], row.get("language", "en"), row["user_id"]
            u_res = supabase.table("users").select("tier").eq("id", user_id).execute()
            if (u_res.data or [{}])[0].get("tier") != "premium":
                continue
            if lang == "sw":
                body = "🛒 *Ni wakati wa kupanga manunuzi!*\n\nAndika *orodha ya manunuzi* au *pantry*."
            else:
                body = "🛒 *Time to plan your shopping!*\n\nType *shopping list* or *pantry* to check what you have."
            send_whatsapp_notification(phone, body)
            supabase.table("user_notification_prefs").update(
                {"last_sent_at": "now()"}
            ).eq("user_id", user_id).eq("notif_type", "shopping_nudge").execute()
    except Exception as e:
        log.error(f"send_shopping_nudges error: {e}")


def handle_notification_settings(user: dict, msg: str) -> str:
    user_id = user["id"]
    lang = user.get("language", "en")
    m = msg.strip().lower()
    tier = user.get("tier", "free")
    DOW_MAP = {
        "sunday": 0, "sun": 0, "jumapili": 0,
        "monday": 1, "mon": 1, "jumatatu": 1,
        "tuesday": 2, "tue": 2, "jumanne": 2,
        "wednesday": 3, "wed": 3, "jumatano": 3,
        "thursday": 4, "thu": 4, "alhamisi": 4,
        "friday": 5, "fri": 5, "ijumaa": 5,
        "saturday": 6, "sat": 6, "jumamosi": 6,
    }
    DOW_NAMES = {0: "Sunday", 1: "Monday", 2: "Tuesday", 3: "Wednesday",
                 4: "Thursday", 5: "Friday", 6: "Saturday"}

    def upsert_pref(notif_type: str, **kwargs):
        supabase.table("user_notification_prefs").upsert(
            {"user_id": user_id, "notif_type": notif_type, **kwargs},
            on_conflict="user_id,notif_type"
        ).execute()

    def parse_hour(text: str) -> int:
        _h = re.search(r"(\d{1,2})(?::00)?\s*(am|pm)?", text)
        if not _h:
            return 8
        h = int(_h.group(1))
        if _h.group(2) == "pm" and h < 12:
            h += 12
        return h

    # Expiry reminder — free feature
    _exp = re.search(r"(?:expiry|expire|expiring|remind).*?(\d+)\s*day", m)
    if _exp or re.search(r"expiry reminder|ukumbusho.*muda", m):
        days = int(_exp.group(1)) if _exp else 2
        upsert_pref("expiry", enabled=True, days_before_expiry=days)
        return (f"✅ I'll remind you *{days} day(s) before* anything expires."
                if lang == "en" else
                f"✅ Nitakukumbusha siku *{days}* kabla kitu kuisha muda wake.")

    if re.search(r"turn off expir|stop expir|disable expir|zima ukumbusho", m):
        upsert_pref("expiry", enabled=False)
        return ("✅ Expiry reminders turned off." if lang == "en" else "✅ Ukumbusho wa muda umezimwa.")

    # Meal plan — premium
    if re.search(r"meal plan|weekly plan|mpango wa chakula", m):
        if tier != "premium":
            return ("⭐ Scheduled meal plans are *Premium*. Type *upgrade* for Ksh 299/month."
                    if lang == "en" else "⭐ Mpango wa chakula ni wa *Premium*. Andika *upgrade*.")
        dow = next((d for w, d in DOW_MAP.items() if w in m), 0)
        hour = parse_hour(m)
        upsert_pref("meal_plan", enabled=True, day_of_week=dow, hour_of_day=hour)
        return (f"✅ Weekly meal plan set for *{DOW_NAMES[dow]} at {hour}:00*."
                if lang == "en" else f"✅ Mpango umewekwa kila *{DOW_NAMES[dow]} saa {hour}*.")

    if re.search(r"turn off meal|stop meal|zima mpango", m):
        upsert_pref("meal_plan", enabled=False)
        return ("✅ Weekly meal plan notifications off." if lang == "en" else "✅ Arifa ya mpango imezimwa.")

    # Shopping nudge — premium
    if re.search(r"shopping remind|shopping nudge|shopping notify|ukumbusho.*ununuzi", m):
        if tier != "premium":
            return ("⭐ Shopping reminders are *Premium*. Type *upgrade*."
                    if lang == "en" else "⭐ Ukumbusho wa ununuzi ni wa *Premium*. Andika *upgrade*.")
        dow = next((d for w, d in DOW_MAP.items() if w in m), 5)
        hour = parse_hour(m)
        upsert_pref("shopping_nudge", enabled=True, day_of_week=dow, hour_of_day=hour)
        return (f"✅ Shopping reminder set for *{DOW_NAMES[dow]} at {hour}:00*."
                if lang == "en" else f"✅ Ukumbusho wa ununuzi: kila *{DOW_NAMES[dow]} saa {hour}*.")

    if re.search(r"turn off shopping|stop shopping|zima ununuzi", m):
        upsert_pref("shopping_nudge", enabled=False)
        return ("✅ Shopping reminders off." if lang == "en" else "✅ Ukumbusho wa ununuzi umezimwa.")

    # Show current settings
    try:
        prefs = supabase.table("user_notification_prefs").select("*").eq("user_id", user_id).execute()
        pref_map = {p["notif_type"]: p for p in (prefs.data or [])}
    except Exception:
        pref_map = {}

    exp = pref_map.get("expiry", {})
    exp_st = f"✅ {exp.get('days_before_expiry', 2)} days before" if exp.get("enabled") else "❌ Off"
    lines = ["🔔 *Your Notifications*\n",
             f"*Expiry reminders:* {exp_st}",
             "  → _expiry reminder 2 days_\n"]
    if tier == "premium":
        mp = pref_map.get("meal_plan", {})
        mp_st = (f"✅ {DOW_NAMES.get(mp.get('day_of_week', 0))} {mp.get('hour_of_day', 8)}:00"
                 if mp.get("enabled") else "❌ Off")
        sh = pref_map.get("shopping_nudge", {})
        sh_st = (f"✅ {DOW_NAMES.get(sh.get('day_of_week', 5))} {sh.get('hour_of_day', 18)}:00"
                 if sh.get("enabled") else "❌ Off")
        lines += [f"*Weekly meal plan:* {mp_st}",
                  "  → _meal plan Sunday 8am_\n",
                  f"*Shopping reminder:* {sh_st}",
                  "  → _shopping reminder Friday 6pm_"]
    else:
        lines += ["*Weekly meal plan:* ⭐ Premium only",
                  "*Shopping reminder:* ⭐ Premium only",
                  "\n_Type *upgrade* for Ksh 299/month_"]
    return "\n".join(lines)


def send_daily_cook_notifications():
    """Send morning breakfast nudge (6am EAT) and evening dinner nudge to daily cooks."""
    from datetime import datetime, timezone
    now_utc = datetime.now(timezone.utc)
    eat_hour = (now_utc.hour + 3) % 24

    try:
        res = supabase.table("users").select(
            "id, whatsapp_number, full_name, language, cooking_style, "
            "planned_meals, dinner_nudge_hour, breakfast_nudge_enabled"
        ).eq("cooking_style", "daily").eq("onboarding_complete", True).execute()

        for u in (res.data or []):
            phone = u.get("whatsapp_number")
            if not phone:
                continue
            name = u.get("full_name", "Friend")
            lang = u.get("language", "en")
            planned = u.get("planned_meals") or ["dinner"]
            dinner_hour = u.get("dinner_nudge_hour") or 17

            # Morning breakfast nudge at 6am EAT
            if eat_hour == 6 and u.get("breakfast_nudge_enabled") and "breakfast" in planned:
                if lang == "sw":
                    body = (f"🌅 Habari za asubuhi, *{name}*!\n\n"
                            "Unataka nini kwa kiamsha kinywa leo? 🍳\n\n"
                            "1️⃣ Nyepesi (uji, matunda)\n"
                            "2️⃣ Nzito (mayai, mkate, sausage)\n"
                            "3️⃣ Ya haraka (chini ya dakika 15)\n"
                            "4️⃣ Shangaza mimi!")
                else:
                    body = (f"🌅 Good morning, *{name}*!\n\n"
                            "What are you in the mood for breakfast today? 🍳\n\n"
                            "1️⃣ Light (porridge, fruit)\n"
                            "2️⃣ Hearty (eggs, bread, sausage)\n"
                            "3️⃣ Quick (under 15 min)\n"
                            "4️⃣ Surprise me!")
                send_whatsapp_notification(phone, body)
                supabase.table("users").update({
                    "awaiting_mood_response": True, "mood_meal_type": "breakfast"
                }).eq("id", u["id"]).execute()

            # Evening dinner nudge at user-set hour
            if eat_hour == dinner_hour and "dinner" in planned:
                if lang == "sw":
                    body = (f"🌙 Habari za jioni, *{name}*!\n\n"
                            "Unataka nini kwa chakula cha jioni leo? 🍽️\n\n"
                            "1️⃣ Nyepesi\n"
                            "2️⃣ Nzito (mchuzi, ugali)\n"
                            "3️⃣ Ya haraka\n"
                            "4️⃣ Tofauti kidogo\n"
                            "5️⃣ Shangaza mimi!")
                else:
                    body = (f"🌙 Hey *{name}*! Dinner time soon 🍽️\n\n"
                            "What are you in the mood for tonight?\n\n"
                            "1️⃣ Light\n"
                            "2️⃣ Hearty (stew, ugali)\n"
                            "3️⃣ Quick\n"
                            "4️⃣ Something different\n"
                            "5️⃣ Surprise me!")
                send_whatsapp_notification(phone, body)
                supabase.table("users").update({
                    "awaiting_mood_response": True, "mood_meal_type": "dinner"
                }).eq("id", u["id"]).execute()

    except Exception as e:
        log.error(f"send_daily_cook_notifications error: {e}")


def send_menu_plan_dinner_nudges():
    """Send 5pm nudge to menu planners: tonight's dinner from their meal plan."""
    from datetime import datetime, timezone, date
    now_utc = datetime.now(timezone.utc)
    eat_hour = (now_utc.hour + 3) % 24
    today_dow = date.today().weekday()  # 0=Monday

    try:
        res = supabase.table("users").select(
            "id, whatsapp_number, full_name, language, dinner_nudge_hour"
        ).eq("cooking_style", "menu").eq("onboarding_complete", True).execute()

        for u in (res.data or []):
            phone = u.get("whatsapp_number")
            if not phone:
                continue
            dinner_hour = u.get("dinner_nudge_hour") or 17
            if eat_hour != dinner_hour:
                continue
            name = u.get("full_name", "Friend")
            lang = u.get("language", "en")

            # Look up tonight's dinner from their active meal plan
            plan = get_active_meal_plan(u["id"])
            tonight = None
            if plan:
                for item in plan.get("items", []):
                    if item["day_of_week"] == today_dow and item["meal_type"] == "dinner":
                        tonight = item["recipe_name"]
                        break

            if tonight:
                if lang == "sw":
                    body = (f"🌙 Habari za jioni, *{name}*!\n\n"
                            f"Chakula cha jioni leo kulingana na ratiba yako:\n"
                            f"*{tonight}* 🍽️\n\n"
                            "Una vitu vyote unavyohitaji? Jibu *ndiyo* au niambie unakosa nini.")
                else:
                    body = (f"🌙 Hey *{name}*! According to your menu, tonight's dinner is:\n\n"
                            f"*{tonight}* 🍽️\n\n"
                            "Do you have everything you need? Reply *yes* or tell me what you're missing.")
                send_whatsapp_notification(phone, body)
            else:
                # No plan for today — prompt them to decide on the spot
                if lang == "sw":
                    body = (f"🌙 Habari za jioni, *{name}*! "
                            "Jioni hii hujapanga chakula. Unataka nini leo? 🍽️")
                else:
                    body = (f"🌙 Hey *{name}*! No dinner on your menu for tonight. "
                            "What are you in the mood for? 🍽️")
                send_whatsapp_notification(phone, body)
                supabase.table("users").update({
                    "awaiting_mood_response": True, "mood_meal_type": "dinner"
                }).eq("id", u["id"]).execute()

    except Exception as e:
        log.error(f"send_menu_plan_dinner_nudges error: {e}")


# ── /notify endpoint (called hourly by Railway cron) ──────────────────────────
@app.route("/notify", methods=["POST"])
def notify():
    secret = request.headers.get("X-Notify-Secret", "")
    expected = os.environ.get("NOTIFY_SECRET", "")
    if expected and secret != expected:
        return {"error": "unauthorized"}, 401
    send_expiry_notifications()
    send_meal_plan_notifications()
    send_shopping_nudges()
    send_daily_cook_notifications()
    send_menu_plan_dinner_nudges()
    send_premium_expiry_reminders()
    return {"status": "ok"}


@app.route("/mpesa-callback", methods=["POST"])
def mpesa_callback():
    """Daraja STK push callback — called by Safaricom when payment completes or fails."""
    try:
        body = request.get_json(force=True) or {}
        stk = body.get("Body", {}).get("stkCallback", {})
        result_code = stk.get("ResultCode")
        checkout_id = stk.get("CheckoutRequestID", "")
        log.info(f"M-Pesa callback: code={result_code} checkout={checkout_id}")

        if result_code != 0:
            # Payment failed or cancelled — mark pending payment as failed
            supabase.table("payments").update({"status": "failed"}).eq(
                "mpesa_checkout_request_id", checkout_id
            ).execute()
            return {"ResultCode": 0, "ResultDesc": "Accepted"}, 200

        # Extract receipt number from callback metadata
        items = stk.get("CallbackMetadata", {}).get("Item", [])
        meta = {i["Name"]: i.get("Value") for i in items}
        receipt = str(meta.get("MpesaReceiptNumber", ""))

        # Find the pending payment
        res = supabase.table("payments").select("id, user_id").eq(
            "mpesa_checkout_request_id", checkout_id
        ).eq("status", "pending").execute()
        if not res.data:
            log.warning(f"No pending payment found for checkout {checkout_id}")
            return {"ResultCode": 0, "ResultDesc": "Accepted"}, 200

        payment = res.data[0]
        pay_id  = payment["id"]
        user_id = payment["user_id"]

        # Confirm + upgrade
        _confirm_payment(pay_id, user_id, receipt=receipt, method="mpesa")

        # Fetch user to send WhatsApp confirmation
        try:
            u_res = supabase.table("users").select(
                "phone_number, name, language"
            ).eq("id", user_id).single().execute()
            u = u_res.data
            phone = u.get("phone_number", "")
            name  = (u.get("name") or "").split()[0] or "Friend"
            sw    = u.get("language") == "sw"
            from datetime import datetime as _dt, timezone as _tz, timedelta as _td
            expiry = (_dt.now(_tz.utc) + _td(days=PREMIUM_DAYS)).strftime("%d %b %Y")
            if sw:
                msg = (
                    f"🎉 *Hongera {name}! Uko Premium sasa!*\n\n"
                    f"✅ Nambari ya M-Pesa: *{receipt}*\n"
                    f"📅 Inaisha: *{expiry}*\n\n"
                    "Unaweza sasa kupata:\n"
                    "🛒 Orodha ya ununuzi iliyopimwa — andika *hosting shopping list*\n"
                    "📋 Ratiba ya kupika mapema — andika *cook ahead schedule*\n"
                    "🤖 Menyu ya AI — andika *ninataka kupanga karamu*\n\n"
                    "_Utakumbushwa siku 5 kabla ya mwisho wa mwezi wako._"
                )
            else:
                msg = (
                    f"🎉 *Welcome to Premium, {name}!*\n\n"
                    f"✅ M-Pesa receipt: *{receipt}*\n"
                    f"📅 Expires: *{expiry}*\n\n"
                    "You can now access:\n"
                    "🛒 Scaled shopping lists — type *hosting shopping list*\n"
                    "📋 Cook-ahead schedules — type *cook ahead schedule*\n"
                    "🤖 AI menu generation — type *I'm hosting*\n\n"
                    "_You'll get a reminder 5 days before your month ends._"
                )
            if phone:
                send_whatsapp_message(phone, msg)
        except Exception as e:
            log.error(f"post-payment WhatsApp send failed: {e}")

    except Exception as e:
        log.error(f"mpesa_callback error: {e}")

    return {"ResultCode": 0, "ResultDesc": "Accepted"}, 200


@app.route("/health")
def health():
    return {"status": "ok", "bot": "Tunapika"}


if __name__ == "__main__":
    app.run(debug=True, port=8000)
