import math
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import models, schemas
from .auth import router as auth_router
from .database import Base, SessionLocal, engine, get_db
from .security import require_staff_access

Base.metadata.create_all(bind=engine)

BASE_DIR = Path(__file__).resolve().parent.parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"

SERVICE_FEE_FCFA = 100.0
BASE_DELIVERY_FEE_FCFA = 1000.0
LONG_DISTANCE_DELIVERY_FEE_FCFA = 1500.0
MAX_BASE_DISTANCE_KM = 10.0

# Deux points "zéro" de référence à Yaoundé (Marché Mokolo et Marché Fondis / Mfoundi)
HUB_POINTS: Dict[str, Tuple[float, float]] = {
    "Marché Mokolo": (3.8755, 11.5008),
    "Marché Mfoundi": (3.8618, 11.5194),
}

# Coordonnées approximatives de quartiers de Yaoundé pour estimation quand le GPS exact n'est pas transmis
QUARTIER_COORDS: Dict[str, Tuple[float, float]] = {
    "mokolo": (3.8755, 11.5008),
    "mfoundi": (3.8618, 11.5194),
    "tsinga": (3.8845, 11.5045),
    "nlongkak": (3.8820, 11.5165),
    "etoudi": (3.9035, 11.5230),
    "emana": (3.9010, 11.5390),
    "mvan": (3.8280, 11.5190),
    "mendong": (3.8240, 11.4740),
    "biyem-assi": (3.8380, 11.4860),
    "biyem assi": (3.8380, 11.4860),
    "melen": (3.8540, 11.4910),
    "ekounou": (3.8510, 11.5350),
    "odza": (3.8020, 11.5190),
    "nkolbisson": (3.8760, 11.4610),
    "soba": (3.9180, 11.5520),
    "nkolfoulou": (3.9480, 11.5580),
    "ngousso": (3.8920, 11.5340),
    "essos": (3.8740, 11.5420),
    "minboman": (3.8580, 11.5640),
    "ahala": (3.8120, 11.5410),
    "simbock": (3.7980, 11.4720),
    "oyomabang": (3.8940, 11.4790),
}

DEFAULT_CATEGORIES = [
    ("Boissons", "boissons"),
    ("Viandes", "viandes"),
    ("Poissons", "poissons"),
    ("Huiles & Condiments", "huiles-condiments"),
    ("Fruits & Légumes", "fruits-legumes"),
    ("Céréales & Riz", "cereales-riz"),
    ("Produits laitiers & Œufs", "produits-laitiers-oeufs"),
    ("Épicerie & Conserves", "epicerie-conserves"),
]

NUMBER_WORDS = {
    "un": 1.0,
    "une": 1.0,
    "deux": 2.0,
    "trois": 3.0,
    "quatre": 4.0,
    "cinq": 5.0,
    "six": 6.0,
    "sept": 7.0,
    "huit": 8.0,
    "neuf": 9.0,
    "dix": 10.0,
    "demi": 0.5,
    "demie": 0.5,
}

STOPWORDS_LISTE = {
    "de",
    "du",
    "des",
    "la",
    "le",
    "les",
    "un",
    "une",
    "et",
    "ou",
    "au",
    "aux",
    "en",
    "pour",
    "avec",
    "sans",
    "je",
    "veux",
    "voudrais",
    "faut",
    "il",
    "me",
    "donne",
    "moi",
    "acheter",
    "prendre",
    "kilo",
    "kilos",
    "kg",
    "litre",
    "litres",
    "bouteille",
    "bouteilles",
    "unite",
    "unites",
    "motte",
    "mottes",
    "tas",
    "sachet",
    "sachets",
    "bidon",
    "bidons",
    "gramme",
    "grammes",
}

# Stockage léger en mémoire des positions GPS de suivi par commande (clé : order_id)
ORDER_LIVE_TRACKING: Dict[int, dict] = {}


class DriverLocationUpdate(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    note: Optional[str] = None


app = FastAPI(
    title="O'Market API",
    description="Backend officiel et sécurisé de la plateforme O'Market (Cameroun).",
    version="1.9.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)


def strip_accents(value: str) -> str:
    normalized = unicodedata.normalize("NFD", value or "")
    return "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")


def _match_default_category_id(
    old_cat_name: Optional[str], created_cats: List[models.Category]
) -> Optional[int]:
    if not old_cat_name:
        return None
    norm_old = strip_accents(old_cat_name).lower().strip()
    by_slug = {c.slug: c.id for c in created_cats if c.slug}

    if "boisson" in norm_old:
        return by_slug.get("boissons")
    if "viande" in norm_old:
        return by_slug.get("viandes")
    if "poisson" in norm_old:
        return by_slug.get("poissons")
    if "huile" in norm_old or "condiment" in norm_old or "epice" in norm_old:
        return by_slug.get("huiles-condiments")
    if "fruit" in norm_old or "legume" in norm_old or "vivre" in norm_old:
        return by_slug.get("fruits-legumes")
    if "cereale" in norm_old or "riz" in norm_old or "graine" in norm_old:
        return by_slug.get("cereales-riz")
    if "lait" in norm_old or "oeuf" in norm_old or "œuf" in norm_old:
        return by_slug.get("produits-laitiers-oeufs")
    if "epicerie" in norm_old or "conserve" in norm_old:
        return by_slug.get("epicerie-conserves")
    return None


def seed_default_categories(db: Session, force_reset: bool = False) -> None:
    if force_reset or db.query(models.Category).count() == 0:
        old_cats_by_id = {
            c.id: c.name for c in db.query(models.Category).all()
        }
        product_old_cat_names = {
            p.id: old_cats_by_id.get(p.category_id)
            for p in db.query(models.Product).all()
        }

        db.query(models.Product).update({models.Product.category_id: None})
        db.query(models.Category).delete()
        db.flush()

        created_cats: List[models.Category] = []
        for cat_name, cat_slug in DEFAULT_CATEGORIES:
            cat_obj = models.Category(name=cat_name, slug=cat_slug)
            db.add(cat_obj)
            created_cats.append(cat_obj)
        db.flush()

        for prod in db.query(models.Product).all():
            mapped_id = _match_default_category_id(
                product_old_cat_names.get(prod.id), created_cats
            )
            if mapped_id is not None:
                prod.category_id = mapped_id

        db.commit()


@app.on_event("startup")
def on_startup_seed_categories():
    db = SessionLocal()
    try:
        seed_default_categories(db, force_reset=False)
    finally:
        db.close()


def phonetic_fr_africa(word: str) -> str:
    w = strip_accents((word or "").lower().strip())
    w = re.sub(r"[^a-z0-9]", "", w)
    if not w:
        return ""

    w = w.replace("eau", "o").replace("au", "o")
    w = w.replace("ou", "u")
    w = w.replace("oi", "wa").replace("oa", "wa")
    w = w.replace("ph", "f")
    w = w.replace("qu", "k").replace("ck", "k").replace("q", "k")
    w = re.sub(r"c(?=[eiy])", "s", w)
    w = w.replace("c", "k")
    w = w.replace("gu", "g")
    w = re.sub(r"g(?=[eiy])", "j", w)
    w = w.replace("ill", "y").replace("ll", "y")
    w = w.replace("gn", "ny")
    w = w.replace("ch", "sh")
    w = w.replace("h", "")
    w = w.replace("z", "s")
    w = w.replace("w", "v")
    w = re.sub(r"([a-z])\1+", r"\1", w)
    if len(w) > 3:
        w = re.sub(r"[ets]$", "", w)
    return w


def word_similarity(token_a: str, token_b: str) -> float:
    clean_a = re.sub(r"[^a-z0-9]", "", strip_accents(token_a.lower()))
    clean_b = re.sub(r"[^a-z0-9]", "", strip_accents(token_b.lower()))
    if not clean_a or not clean_b:
        return 0.0
    if clean_a == clean_b:
        return 1.0

    raw_ratio = SequenceMatcher(None, clean_a, clean_b).ratio()

    phon_a = phonetic_fr_africa(clean_a)
    phon_b = phonetic_fr_africa(clean_b)
    if phon_a and phon_b and phon_a == phon_b:
        return 0.94

    phon_ratio = SequenceMatcher(None, phon_a, phon_b).ratio() if (phon_a and phon_b) else 0.0

    prefix_bonus = 0.0
    if len(clean_a) >= 2 and (clean_b.startswith(clean_a) or clean_a.startswith(clean_b)):
        prefix_bonus = 0.78 if len(clean_a) >= 3 else 0.66

    return max(raw_ratio, phon_ratio, prefix_bonus)


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r_earth = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    return 2.0 * r_earth * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def resolve_destination_coords(
    address: str, landmark: Optional[str], dest_lat: Optional[float] = None, dest_lng: Optional[float] = None
) -> Tuple[float, float, str]:
    if dest_lat is not None and dest_lng is not None:
        return float(dest_lat), float(dest_lng), "gps"

    combined = strip_accents(f"{address or ''} {landmark or ''}").lower()
    for q_key, (qlat, qlng) in QUARTIER_COORDS.items():
        if q_key in combined:
            return qlat, qlng, f"quartier:{q_key}"

    return 3.8680, 11.5150, "estimation_centre"


def calculate_delivery_pricing_from_hubs(
    address: str,
    landmark: Optional[str],
    dest_lat: Optional[float] = None,
    dest_lng: Optional[float] = None,
) -> Tuple[str, float, float, str, Tuple[float, float], Tuple[float, float]]:
    d_lat, d_lng, _src = resolve_destination_coords(address, landmark, dest_lat, dest_lng)

    best_hub = "Marché Mfoundi"
    best_hub_coords = HUB_POINTS[best_hub]
    best_dist = float("inf")

    for hub_name, (h_lat, h_lng) in HUB_POINTS.items():
        dist_km = round(haversine_km(h_lat, h_lng, d_lat, d_lng) * 1.18, 2)
        if dist_km < best_dist:
            best_dist = dist_km
            best_hub = hub_name
            best_hub_coords = (h_lat, h_lng)

    if best_dist <= MAX_BASE_DISTANCE_KM:
        fee = BASE_DELIVERY_FEE_FCFA
        zone_label = f"<= {int(MAX_BASE_DISTANCE_KM)} km ({best_hub})"
    else:
        fee = LONG_DISTANCE_DELIVERY_FEE_FCFA
        zone_label = f"> {int(MAX_BASE_DISTANCE_KM)} km ({best_hub})"

    return zone_label, fee, best_dist, best_hub, best_hub_coords, (d_lat, d_lng)


def extract_quantity_for_match(text: str, start_idx: int, default_unit: str) -> Tuple[float, str]:
    window = text[max(0, start_idx - 28) : min(len(text), start_idx + 28)]

    gram_match = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:g|gr|grammes?)\b", window)
    if gram_match and default_unit in ("kg", "g", "unité"):
        grams = float(gram_match.group(1).replace(",", "."))
        if default_unit == "kg":
            return round(grams / 1000.0, 3), "kg"
        return grams, "g"

    kg_match = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:kg|kilos?|kilogrammes?)\b", window)
    if kg_match:
        kg_val = float(kg_match.group(1).replace(",", "."))
        if default_unit == "g":
            return kg_val * 1000.0, "g"
        return kg_val, "kg"

    unit_match = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(?:mottes?|tas|sachets?|bidons?|bouteilles?|litres?|l|pièces?|pieces?)?\b",
        window,
    )
    if unit_match:
        qty_val = float(unit_match.group(1).replace(",", "."))
        if qty_val > 0:
            return qty_val, default_unit

    for word, val in NUMBER_WORDS.items():
        if re.search(rf"\b{re.escape(word)}\b", window):
            return val, default_unit

    return 1.0, default_unit


@app.get("/api/health")
def api_health():
    return {
        "app": "O'Market API",
        "status": "online",
        "message": "Le moteur de O'Market tourne à plein régime",
    }


@app.get("/")
def read_root():
    index_file = FRONTEND_DIR / "index.html"
    if index_file.is_file():
        return FileResponse(index_file)
    return {
        "app": "O'Market API",
        "status": "online",
        "message": "Le moteur de O'Market tourne à plein régime",
    }


@app.head("/")
def head_root():
    return {"status": "online"}


@app.get("/api/delivery-quote")
def get_delivery_quote(
    address: str = Query(default=""),
    landmark: Optional[str] = Query(default=None),
    lat: Optional[float] = Query(default=None),
    lng: Optional[float] = Query(default=None),
):
    zone_label, fee, dist_km, hub_name, hub_coords, dest_coords = calculate_delivery_pricing_from_hubs(
        address, landmark, lat, lng
    )
    return {
        "delivery_zone": zone_label,
        "delivery_fee": fee,
        "distance_km": dist_km,
        "hub_name": hub_name,
        "hub_coords": {"lat": hub_coords[0], "lng": hub_coords[1]},
        "dest_coords": {"lat": dest_coords[0], "lng": dest_coords[1]},
        "hubs": {k: {"lat": v[0], "lng": v[1]} for k, v in HUB_POINTS.items()},
    }


# --- CATÉGORIES / RAYONS ---
@app.get("/api/categories", response_model=List[schemas.CategoryOut])
def list_categories(db: Session = Depends(get_db)):
    seed_default_categories(db, force_reset=False)
    return db.query(models.Category).order_by(models.Category.id.asc()).all()


@app.post(
    "/api/categories/reset-defaults",
    response_model=List[schemas.CategoryOut],
    dependencies=[Depends(require_staff_access)],
)
def reset_default_categories(db: Session = Depends(get_db)):
    seed_default_categories(db, force_reset=True)
    return db.query(models.Category).order_by(models.Category.id.asc()).all()


@app.post(
    "/api/categories/sync-defaults",
    response_model=List[schemas.CategoryOut],
    dependencies=[Depends(require_staff_access)],
)
def sync_default_categories(db: Session = Depends(get_db)):
    seed_default_categories(db, force_reset=True)
    return db.query(models.Category).order_by(models.Category.id.asc()).all()


@app.post(
    "/api/categories",
    response_model=schemas.CategoryOut,
    status_code=201,
    dependencies=[Depends(require_staff_access)],
)
def create_category(payload: schemas.CategoryCreate, db: Session = Depends(get_db)):
    clean_name = payload.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Le nom de la catégorie est obligatoire.")

    clean_slug = (
        payload.slug.strip().lower()
        if payload.slug and payload.slug.strip()
        else re.sub(r"[^a-z0-9]+", "-", strip_accents(clean_name).lower()).strip("-")
    )
    category = models.Category(
        name=clean_name,
        slug=clean_slug,
        icon_url=payload.icon_url,
    )
    db.add(category)
    db.commit()
    db.refresh(category)
    return category


@app.patch(
    "/api/categories/{category_id}",
    response_model=schemas.CategoryOut,
    dependencies=[Depends(require_staff_access)],
)
def update_category(
    category_id: int, payload: schemas.CategoryUpdate, db: Session = Depends(get_db)
):
    category = db.query(models.Category).filter(models.Category.id == category_id).first()
    if not category:
        raise HTTPException(status_code=404, detail="Catégorie introuvable.")

    if payload.name is not None:
        clean_name = payload.name.strip()
        if not clean_name:
            raise HTTPException(status_code=400, detail="Le nom ne peut pas être vide.")
        category.name = clean_name
        if not payload.slug:
            category.slug = re.sub(
                r"[^a-z0-9]+", "-", strip_accents(clean_name).lower()
            ).strip("-")

    if payload.slug is not None and payload.slug.strip():
        category.slug = re.sub(
            r"[^a-z0-9]+", "-", strip_accents(payload.slug.strip()).lower()
        ).strip("-")

    if payload.icon_url is not None:
        category.icon_url = payload.icon_url.strip() or None

    db.commit()
    db.refresh(category)
    return category


@app.delete(
    "/api/categories/{category_id}",
    dependencies=[Depends(require_staff_access)],
)
def delete_category(category_id: int, db: Session = Depends(get_db)):
    category = db.query(models.Category).filter(models.Category.id == category_id).first()
    if not category:
        raise HTTPException(status_code=404, detail="Catégorie introuvable.")

    db.query(models.Product).filter(models.Product.category_id == category_id).update(
        {models.Product.category_id: None}
    )
    db.delete(category)
    db.commit()
    return {"success": True, "deleted_id": category_id}


# --- GESTION DES RÔLES ÉQUIPE ---
@app.get(
    "/api/users",
    response_model=List[schemas.UserOut],
    dependencies=[Depends(require_staff_access)],
)
def list_users(db: Session = Depends(get_db)):
    return db.query(models.User).order_by(models.User.id.desc()).all()


@app.patch(
    "/api/users/{user_id}/role",
    response_model=schemas.UserOut,
    dependencies=[Depends(require_staff_access)],
)
def update_user_role(
    user_id: int, payload: schemas.UserRoleUpdate, db: Session = Depends(get_db)
):
    allowed_roles = {"client", "driver", "admin"}
    clean_role = payload.role.strip().lower()
    if clean_role not in allowed_roles:
        raise HTTPException(
            status_code=400,
            detail="Rôle invalide. Valeurs autorisées : client, driver, admin.",
        )

    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Utilisateur introuvable.")

    user.role = clean_role
    db.commit()
    db.refresh(user)
    return user


# --- PRODUITS, UNITÉS, PRIX & PROMOTIONS ---
@app.get("/api/products", response_model=List[schemas.ProductOut])
def get_products(
    category_id: Optional[int] = Query(default=None), db: Session = Depends(get_db)
):
    query = db.query(models.Product)
    if category_id is not None:
        query = query.filter(models.Product.category_id == category_id)
    return query.order_by(models.Product.id.desc()).all()


@app.post(
    "/api/products",
    response_model=schemas.ProductOut,
    status_code=201,
    dependencies=[Depends(require_staff_access)],
)
def create_product(payload: schemas.ProductCreate, db: Session = Depends(get_db)):
    product = models.Product(
        category_id=payload.category_id,
        name=payload.name.strip(),
        description=payload.description,
        price=payload.price,
        unit_label=payload.unit_label.strip().lower(),
        unit_step=payload.unit_step,
        image_url=payload.image_url,
        is_sponsored=payload.is_sponsored,
        stock=payload.stock,
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


@app.patch(
    "/api/products/{product_id}",
    response_model=schemas.ProductOut,
    dependencies=[Depends(require_staff_access)],
)
def update_product(
    product_id: int, payload: schemas.ProductUpdate, db: Session = Depends(get_db)
):
    product = db.query(models.Product).filter(models.Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Produit introuvable.")

    updates = payload.model_dump(exclude_unset=True)
    if "unit_label" in updates and updates["unit_label"]:
        updates["unit_label"] = updates["unit_label"].strip().lower()

    for key, value in updates.items():
        setattr(product, key, value)

    db.commit()
    db.refresh(product)
    return product


@app.delete(
    "/api/products/{product_id}",
    dependencies=[Depends(require_staff_access)],
)
def delete_product(product_id: int, db: Session = Depends(get_db)):
    product = db.query(models.Product).filter(models.Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Produit introuvable.")

    db.delete(product)
    db.commit()
    return {"success": True, "deleted_id": product_id}


# --- BANNIÈRES / PROMOS ---
@app.get("/api/banners", response_model=List[schemas.BannerOut])
def get_banners(db: Session = Depends(get_db)):
    return db.query(models.AdsBanner).order_by(models.AdsBanner.id.desc()).all()


@app.post(
    "/api/banners",
    response_model=schemas.BannerOut,
    status_code=201,
    dependencies=[Depends(require_staff_access)],
)
def create_banner(payload: schemas.BannerCreate, db: Session = Depends(get_db)):
    banner = models.AdsBanner(
        title=payload.title,
        image_url=payload.image_url.strip(),
        target_url=payload.target_url,
        is_active=payload.is_active,
    )
    db.add(banner)
    db.commit()
    db.refresh(banner)
    return banner


# --- LISTE MAGIQUE PHONÉTIQUE & TOLÉRANTE AUX ACCENTS / FAUTES ---
@app.post("/api/smart-list")
def parse_smart_list(payload: schemas.SmartListRequest, db: Session = Depends(get_db)):
    raw = payload.raw_text.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Le texte de la liste est vide.")

    text = raw.lower()
    raw_words = [
        (m.group(0), m.start())
        for m in re.finditer(r"[a-zA-ZÀ-ÿ0-9']+", text)
        if len(m.group(0)) >= 2 and strip_accents(m.group(0).lower()) not in STOPWORDS_LISTE
    ]

    db_products = db.query(models.Product).all()
    detected_items: List[Dict] = []
    suggestions: List[Dict] = []
    seen_ids = set()

    for prod in db_products:
        prod_tokens = [
            t
            for t in re.split(r"[^a-zA-ZÀ-ÿ0-9]+", prod.name.lower())
            if len(t) >= 2 and strip_accents(t) not in STOPWORDS_LISTE
        ]
        if not prod_tokens:
            prod_tokens = [prod.name.lower().strip()]

        best_score = 0.0
        best_pos = 0
        matched_word = ""

        for user_word, pos in raw_words:
            for p_tok in prod_tokens:
                score = word_similarity(user_word, p_tok)
                if score > best_score:
                    best_score = score
                    best_pos = pos
                    matched_word = user_word

        default_unit = (prod.unit_label or "unité").lower()
        qty, resolved_unit = extract_quantity_for_match(text, best_pos, default_unit)
        unit_price = float(prod.price)

        entry = {
            "product_id": prod.id,
            "product_name": prod.name,
            "quantity": qty,
            "unit_label": resolved_unit,
            "unit_price": unit_price,
            "line_total": round(qty * unit_price, 2),
            "confidence": round(best_score, 2),
            "matched_term": matched_word,
        }

        if best_score >= 0.74 and prod.id not in seen_ids:
            seen_ids.add(prod.id)
            detected_items.append(entry)
        elif 0.56 <= best_score < 0.74 and prod.id not in seen_ids:
            seen_ids.add(prod.id)
            suggestions.append(entry)

    detected_items.sort(key=lambda x: x["confidence"], reverse=True)
    suggestions.sort(key=lambda x: x["confidence"], reverse=True)

    total_estime = round(
        sum(item["quantity"] * item["unit_price"] for item in detected_items), 2
    )

    if detected_items:
        msg = "Liste analysée avec succès par O'Market."
    elif suggestions:
        msg = "Aucune correspondance exacte, mais voici les produits les plus proches."
    else:
        msg = "Aucun produit du catalogue ne correspond encore à cette saisie."

    return {
        "success": True,
        "raw_input": raw,
        "parsed_items": detected_items,
        "suggestions": suggestions[:6],
        "total_estimated": total_estime,
        "message": msg,
    }


def _build_order_out(db: Session, ord_obj: models.Order) -> dict:
    items = (
        db.query(models.OrderItem)
        .filter(models.OrderItem.order_id == ord_obj.id)
        .all()
    )
    _, _, dist_km, hub_name, hub_coords, dest_coords = calculate_delivery_pricing_from_hubs(
        ord_obj.delivery_address, ord_obj.landmark
    )
    live_pos = ORDER_LIVE_TRACKING.get(ord_obj.id)
    base_dict = schemas.OrderOut.model_validate(ord_obj).model_dump()
    base_dict["items"] = [schemas.OrderItemOut.model_validate(i).model_dump() for i in items]
    base_dict["tracking"] = {
        "distance_km": dist_km,
        "hub_name": hub_name,
        "hub_coords": {"lat": hub_coords[0], "lng": hub_coords[1]},
        "dest_coords": {"lat": dest_coords[0], "lng": dest_coords[1]},
        "driver_coords": live_pos,
        "hubs": {k: {"lat": v[0], "lng": v[1]} for k, v in HUB_POINTS.items()},
    }
    return base_dict


# --- HISTORIQUE & SUIVI CARTE CLIENT ---
@app.get("/api/my-orders")
def get_my_orders(
    user_id: int = Query(..., gt=0), db: Session = Depends(get_db)
):
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Client introuvable.")

    orders = (
        db.query(models.Order)
        .filter(models.Order.user_id == user_id)
        .order_by(models.Order.id.desc())
        .all()
    )
    return [_build_order_out(db, ord_obj) for ord_obj in orders]


@app.get("/api/orders/{order_id}/tracking")
def get_order_tracking(order_id: int, db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Commande introuvable.")
    return _build_order_out(db, order)["tracking"]


@app.patch("/api/orders/{order_id}/location")
def update_order_location(
    order_id: int, payload: DriverLocationUpdate, db: Session = Depends(get_db)
):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Commande introuvable.")
    ORDER_LIVE_TRACKING[order_id] = {
        "lat": payload.lat,
        "lng": payload.lng,
        "note": payload.note or "En déplacement",
    }
    return {"success": True, "order_id": order_id, "driver_coords": ORDER_LIVE_TRACKING[order_id]}


# --- COMMANDES & LOGISTIQUE ---
@app.get(
    "/api/orders",
    dependencies=[Depends(require_staff_access)],
)
def list_orders(db: Session = Depends(get_db)):
    orders = db.query(models.Order).order_by(models.Order.id.desc()).all()
    return [_build_order_out(db, ord_obj) for ord_obj in orders]


@app.post("/api/orders")
def create_order(order: schemas.OrderCreate, db: Session = Depends(get_db)):
    if not order.items:
        raise HTTPException(
            status_code=400, detail="La commande doit contenir au moins un article."
        )

    if not order.delivery_address.strip():
        raise HTTPException(
            status_code=400, detail="L'adresse de livraison est obligatoire."
        )

    resolved_user_id = order.user_id
    if resolved_user_id is None:
        guest_user = (
            db.query(models.User).filter(models.User.phone == "000000000").first()
        )
        if not guest_user:
            guest_user = models.User(
                phone="000000000", full_name="Client Rapide", role="client"
            )
            db.add(guest_user)
            db.commit()
            db.refresh(guest_user)
        resolved_user_id = guest_user.id
    else:
        user_exists = (
            db.query(models.User).filter(models.User.id == resolved_user_id).first()
        )
        if not user_exists:
            raise HTTPException(status_code=404, detail="Utilisateur introuvable.")

    requested_qty_by_id = {}
    requested_unit_by_id = {}
    for item in order.items:
        requested_qty_by_id[item.product_id] = (
            requested_qty_by_id.get(item.product_id, 0.0) + float(item.quantity)
        )
        if item.unit_label and item.unit_label.strip():
            requested_unit_by_id[item.product_id] = item.unit_label.strip().lower()

    verified_lines = []
    items_subtotal = 0.0

    for prod_id, qty in requested_qty_by_id.items():
        product = (
            db.query(models.Product)
            .filter(models.Product.id == prod_id)
            .with_for_update()
            .first()
        )
        if not product:
            raise HTTPException(
                status_code=404,
                detail=f"Produit #{prod_id} introuvable dans le catalogue.",
            )

        stock_units_needed = max(1, math.ceil(qty))
        if product.stock < stock_units_needed:
            raise HTTPException(
                status_code=400,
                detail=f"Stock insuffisant pour '{product.name}' (disponible : {product.stock}).",
            )

        official_unit_price = float(product.price)
        line_total = round(official_unit_price * qty, 2)
        items_subtotal += line_total
        chosen_unit = requested_unit_by_id.get(prod_id) or (product.unit_label or "unité")
        verified_lines.append((product, qty, stock_units_needed, chosen_unit, official_unit_price))

    items_subtotal = round(items_subtotal, 2)
    delivery_zone, delivery_fee, dist_km, hub_name, hub_coords, dest_coords = (
        calculate_delivery_pricing_from_hubs(order.delivery_address, order.landmark)
    )
    service_fee = SERVICE_FEE_FCFA
    total_amount = round(items_subtotal + delivery_fee + service_fee, 2)

    new_order = models.Order(
        user_id=resolved_user_id,
        items_subtotal=items_subtotal,
        delivery_fee=delivery_fee,
        service_fee=service_fee,
        total_amount=total_amount,
        delivery_zone=delivery_zone,
        delivery_address=order.delivery_address.strip(),
        landmark=order.landmark.strip() if order.landmark else None,
        status="pending_payment",
        payment_status="unpaid",
    )
    db.add(new_order)
    db.flush()

    for product, qty, stock_units_needed, chosen_unit, official_unit_price in verified_lines:
        product.stock -= stock_units_needed
        order_item = models.OrderItem(
            order_id=new_order.id,
            product_id=product.id,
            quantity=qty,
            unit_label=chosen_unit,
            unit_price=official_unit_price,
        )
        db.add(order_item)

    db.commit()
    db.refresh(new_order)

    return {
        "success": True,
        "order_id": new_order.id,
        "items_subtotal": items_subtotal,
        "delivery_fee": delivery_fee,
        "service_fee": service_fee,
        "total_amount": total_amount,
        "delivery_zone": delivery_zone,
        "distance_km": dist_km,
        "hub_name": hub_name,
        "status": new_order.status,
        "payment_status": new_order.payment_status,
        "message": "Commande validée et chiffrée par le serveur.",
    }


@app.patch(
    "/api/orders/{order_id}/status",
    dependencies=[Depends(require_staff_access)],
)
def update_order_status(
    order_id: int, payload: schemas.OrderStatusUpdate, db: Session = Depends(get_db)
):
    allowed_statuses = {
        "pending_payment",
        "paid",
        "processing",
        "out_for_delivery",
        "delivered",
        "cancelled",
    }
    allowed_payments = {"unpaid", "paid", "refunded"}

    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Commande introuvable.")

    if payload.status:
        if payload.status not in allowed_statuses:
            raise HTTPException(status_code=400, detail="Statut de commande invalide.")
        order.status = payload.status

    if payload.payment_status:
        if payload.payment_status not in allowed_payments:
            raise HTTPException(status_code=400, detail="Statut de paiement invalide.")
        order.payment_status = payload.payment_status

    db.commit()
    db.refresh(order)
    return _build_order_out(db, order)


@app.delete(
    "/api/orders/{order_id}",
    dependencies=[Depends(require_staff_access)],
)
def delete_order(order_id: int, db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Commande introuvable.")

    ORDER_LIVE_TRACKING.pop(order_id, None)
    db.query(models.OrderItem).filter(models.OrderItem.order_id == order_id).delete()
    db.delete(order)
    db.commit()
    return {"success": True, "deleted_order_id": order_id}


if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")