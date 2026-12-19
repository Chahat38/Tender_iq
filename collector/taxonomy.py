"""Deterministic geography and sector inference for collected tenders.

The Pakistani portals fill ``location``, ``province``, ``sector`` and
``department`` inconsistently (most adapters only know the jurisdiction,
some know a city, none classify the work). That left the browse filters
looking broken: a province dropdown built from stored values had a couple
of entries, the city list was nearly empty and the sector/department
facets had no data at all.

This module closes that gap with closed vocabularies:

* a list of Pakistani cities mapped to their province,
* province names plus the common aliases used by portals,
* keyword rules for the procurement sector and the procuring department.

Everything is derived from text the source already states (title,
organization, description, scraped location). Nothing is invented when
the text says nothing: :func:`derive_taxonomy` returns an empty mapping
in that case, and existing adapter-supplied values are never overwritten.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:  # pragma: no cover - typing only
    from models import NormalizedOpportunity

# ---------------------------------------------------------------------------
# Provinces
# ---------------------------------------------------------------------------

PROVINCE_NAMES: tuple[str, ...] = (
    "Punjab",
    "Sindh",
    "Khyber Pakhtunkhwa",
    "Balochistan",
    "Gilgit-Baltistan",
    "Azad Jammu & Kashmir",
    "Islamabad Capital Territory",
)

_PROVINCE_ALIASES: dict[str, str] = {
    "punjab": "Punjab",
    "sindh": "Sindh",
    "sind": "Sindh",
    "khyber pakhtunkhwa": "Khyber Pakhtunkhwa",
    "khyber-pakhtunkhwa": "Khyber Pakhtunkhwa",
    "khyber pukhtunkhwa": "Khyber Pakhtunkhwa",
    "kpk": "Khyber Pakhtunkhwa",
    "kp": "Khyber Pakhtunkhwa",
    "nwfp": "Khyber Pakhtunkhwa",
    "balochistan": "Balochistan",
    "baluchistan": "Balochistan",
    "gilgit-baltistan": "Gilgit-Baltistan",
    "gilgit baltistan": "Gilgit-Baltistan",
    "gilgit": "Gilgit-Baltistan",
    "azad jammu & kashmir": "Azad Jammu & Kashmir",
    "azad jammu and kashmir": "Azad Jammu & Kashmir",
    "azad kashmir": "Azad Jammu & Kashmir",
    "ajk": "Azad Jammu & Kashmir",
    "aj&k": "Azad Jammu & Kashmir",
    "islamabad capital territory": "Islamabad Capital Territory",
    "islamabad": "Islamabad Capital Territory",
    "ict": "Islamabad Capital Territory",
}

# ---------------------------------------------------------------------------
# Cities (district capitals and other tendering hubs)
# ---------------------------------------------------------------------------

CITY_PROVINCE: dict[str, str] = {
    # Punjab
    "Lahore": "Punjab",
    "Faisalabad": "Punjab",
    "Rawalpindi": "Punjab",
    "Gujranwala": "Punjab",
    "Multan": "Punjab",
    "Sialkot": "Punjab",
    "Bahawalpur": "Punjab",
    "Sargodha": "Punjab",
    "Sheikhupura": "Punjab",
    "Jhelum": "Punjab",
    "Rahim Yar Khan": "Punjab",
    "Kasur": "Punjab",
    "Sahiwal": "Punjab",
    "Okara": "Punjab",
    "Gujrat": "Punjab",
    "Hafizabad": "Punjab",
    "Khanewal": "Punjab",
    "Muzaffargarh": "Punjab",
    "Mandi Bahauddin": "Punjab",
    "Jhang": "Punjab",
    "Vehari": "Punjab",
    "Chiniot": "Punjab",
    "Dera Ghazi Khan": "Punjab",
    "Layyah": "Punjab",
    "Bhakkar": "Punjab",
    "Mianwali": "Punjab",
    "Nankana Sahib": "Punjab",
    "Toba Tek Singh": "Punjab",
    "Bahawalnagar": "Punjab",
    "Rajanpur": "Punjab",
    "Pakpattan": "Punjab",
    "Attock": "Punjab",
    "Chakwal": "Punjab",
    "Khushab": "Punjab",
    "Narowal": "Punjab",
    "Lodhran": "Punjab",
    "Khanpur": "Punjab",
    "Ahmadpur East": "Punjab",
    "Kamoke": "Punjab",
    "Muridke": "Punjab",
    "Wazirabad": "Punjab",
    "Gojra": "Punjab",
    "Burewala": "Punjab",
    "Jaranwala": "Punjab",
    "Shorkot": "Punjab",
    "Kot Addu": "Punjab",
    "Taunsa": "Punjab",
    "Fort Abbas": "Punjab",
    "Yazman": "Punjab",
    "Hasilpur": "Punjab",
    "Arifwala": "Punjab",
    "Renala Khurd": "Punjab",
    "Daska": "Punjab",
    "Pasrur": "Punjab",
    "Sambrial": "Punjab",
    "Kamalia": "Punjab",
    "Pir Mahal": "Punjab",
    "Mailsi": "Punjab",
    "Bhalwal": "Punjab",
    "Kot Momin": "Punjab",
    "Bhera": "Punjab",
    "Pind Dadan Khan": "Punjab",
    "Dina": "Punjab",
    "Alipur Chatha": "Punjab",
    "Jatoi": "Punjab",
    "Jand": "Punjab",
    "Pindi Bhattian": "Punjab",
    "Sillanwali": "Punjab",
    "Kot Radha Kishan": "Punjab",
    "Chunian": "Punjab",
    "Depalpur": "Punjab",
    "Minchinabad": "Punjab",
    "Liaquatpur": "Punjab",
    "Sadiqabad": "Punjab",
    "Uch Sharif": "Punjab",
    "Mian Channu": "Punjab",
    "Abdul Hakeem": "Punjab",
    "Kabirwala": "Punjab",
    "Shujaabad": "Punjab",
    "Jalalpur Pirwala": "Punjab",
    "Chichawatni": "Punjab",
    "Bhawana": "Punjab",
    "Pattoki": "Punjab",
    "Kanganpur": "Punjab",
    "Kharian": "Punjab",
    "Sarai Alamgir": "Punjab",
    "Gujar Khan": "Punjab",
    "Kahuta": "Punjab",
    "Kallar Kahar": "Punjab",
    "Choa Saidan Shah": "Punjab",
    "Talagang": "Punjab",
    "Hasan Abdal": "Punjab",
    "Fateh Jang": "Punjab",
    "Hazro": "Punjab",
    "Nowshera Virkan": "Punjab",
    "Taxila": "Punjab",
    "Wah Cantonment": "Punjab",
    "Ferozewala": "Punjab",
    "Raiwind": "Punjab",
    "Jhawarian": "Punjab",
    "Ahmadpur Sial": "Punjab",
    "Shakargarh": "Punjab",
    "Zafarwal": "Punjab",
    "Karor Lal Esan": "Punjab",
    "Kallur Kot": "Punjab",
    "Darya Khan": "Punjab",
    "Hujra Shah Muqeem": "Punjab",
    "Kotli Loharan": "Punjab",
    # Sindh
    "Karachi": "Sindh",
    "Hyderabad": "Sindh",
    "Sukkur": "Sindh",
    "Larkana": "Sindh",
    "Nawabshah": "Sindh",
    "Shaheed Benazirabad": "Sindh",
    "Mirpur Khas": "Sindh",
    "Jacobabad": "Sindh",
    "Shikarpur": "Sindh",
    "Khairpur": "Sindh",
    "Dadu": "Sindh",
    "Thatta": "Sindh",
    "Badin": "Sindh",
    "Ghotki": "Sindh",
    "Naushahro Feroze": "Sindh",
    "Sanghar": "Sindh",
    "Umerkot": "Sindh",
    "Mithi": "Sindh",
    "Tharparkar": "Sindh",
    "Kashmore": "Sindh",
    "Kandhkot": "Sindh",
    "Tando Allahyar": "Sindh",
    "Tando Muhammad Khan": "Sindh",
    "Matiari": "Sindh",
    "Jamshoro": "Sindh",
    "Sehwan": "Sindh",
    "Kotri": "Sindh",
    "Rohri": "Sindh",
    "Pano Aqil": "Sindh",
    "Ratodero": "Sindh",
    "Kambar": "Sindh",
    "Mehar": "Sindh",
    "Moro": "Sindh",
    "Diplo": "Sindh",
    "Islamkot": "Sindh",
    "Chachro": "Sindh",
    "Daharki": "Sindh",
    "Ghauspur": "Sindh",
    "Thul": "Sindh",
    "Sijawal": "Sindh",
    "Dokri": "Sindh",
    "Warah": "Sindh",
    "Bhiria": "Sindh",
    "Kandiaro": "Sindh",
    "Halani": "Sindh",
    "Tando Jam": "Sindh",
    "Sann": "Sindh",
    "Manjhand": "Sindh",
    "Johi": "Sindh",
    "Khairpur Nathan Shah": "Sindh",
    "Bulri Shah Karim": "Sindh",
    "Golarchi": "Sindh",
    "Talhar": "Sindh",
    "Sujawal": "Sindh",
    "Mirpur Bathoro": "Sindh",
    "Jati": "Sindh",
    "Shahdadpur": "Sindh",
    "Sinjhoro": "Sindh",
    "Tando Adam": "Sindh",
    "Sakrand": "Sindh",
    "Kazi Ahmed": "Sindh",
    "Naudero": "Sindh",
    "Gambat": "Sindh",
    "Kingri": "Sindh",
    "Sobhodero": "Sindh",
    "Madeji": "Sindh",
    "Bagarji": "Sindh",
    "Karoondi": "Sindh",
    "Nara": "Sindh",
    "Aamri": "Sindh",
    "Jhol": "Sindh",
    "Bhit Shah": "Sindh",
    "Hala": "Sindh",
    "Saeedabad": "Sindh",
    "Khipro": "Sindh",
    "Jam Nawaz Ali": "Sindh",
    "Kot Ghulam Muhammad": "Sindh",
    "Chhor": "Sindh",
    "Samaro": "Sindh",
    "Kunri": "Sindh",
    # Khyber Pakhtunkhwa
    "Peshawar": "Khyber Pakhtunkhwa",
    "Mardan": "Khyber Pakhtunkhwa",
    "Mingora": "Khyber Pakhtunkhwa",
    "Swat": "Khyber Pakhtunkhwa",
    "Abbottabad": "Khyber Pakhtunkhwa",
    "Mansehra": "Khyber Pakhtunkhwa",
    "Kohat": "Khyber Pakhtunkhwa",
    "Bannu": "Khyber Pakhtunkhwa",
    "Dera Ismail Khan": "Khyber Pakhtunkhwa",
    "Charsadda": "Khyber Pakhtunkhwa",
    "Nowshera": "Khyber Pakhtunkhwa",
    "Swabi": "Khyber Pakhtunkhwa",
    "Haripur": "Khyber Pakhtunkhwa",
    "Battagram": "Khyber Pakhtunkhwa",
    "Dir": "Khyber Pakhtunkhwa",
    "Chitral": "Khyber Pakhtunkhwa",
    "Timergara": "Khyber Pakhtunkhwa",
    "Parachinar": "Khyber Pakhtunkhwa",
    "Hangu": "Khyber Pakhtunkhwa",
    "Karak": "Khyber Pakhtunkhwa",
    "Lakki Marwat": "Khyber Pakhtunkhwa",
    "Tank": "Khyber Pakhtunkhwa",
    "Buner": "Khyber Pakhtunkhwa",
    "Shangla": "Khyber Pakhtunkhwa",
    "Malakand": "Khyber Pakhtunkhwa",
    "Batkhela": "Khyber Pakhtunkhwa",
    "Jamrud": "Khyber Pakhtunkhwa",
    "Landi Kotal": "Khyber Pakhtunkhwa",
    "Wana": "Khyber Pakhtunkhwa",
    "Bara": "Khyber Pakhtunkhwa",
    "Daggar": "Khyber Pakhtunkhwa",
    "Alpuri": "Khyber Pakhtunkhwa",
    "Khar": "Khyber Pakhtunkhwa",
    "Samar Bagh": "Khyber Pakhtunkhwa",
    "Madyan": "Khyber Pakhtunkhwa",
    "Bahrain": "Khyber Pakhtunkhwa",
    "Kalam": "Khyber Pakhtunkhwa",
    "Thall": "Khyber Pakhtunkhwa",
    "Havelian": "Khyber Pakhtunkhwa",
    "Ghazi": "Khyber Pakhtunkhwa",
    "Topi": "Khyber Pakhtunkhwa",
    "Takht Bhai": "Khyber Pakhtunkhwa",
    "Zaida": "Khyber Pakhtunkhwa",
    "Razzar": "Khyber Pakhtunkhwa",
    "Shabqadar": "Khyber Pakhtunkhwa",
    "Tangi": "Khyber Pakhtunkhwa",
    "Pabbi": "Khyber Pakhtunkhwa",
    "Akora Khattak": "Khyber Pakhtunkhwa",
    "Jahangira": "Khyber Pakhtunkhwa",
    "Dargai": "Khyber Pakhtunkhwa",
    "Kulachi": "Khyber Pakhtunkhwa",
    "Paharpur": "Khyber Pakhtunkhwa",
    "Daraban": "Khyber Pakhtunkhwa",
    "Miran Shah": "Khyber Pakhtunkhwa",
    "Razmak": "Khyber Pakhtunkhwa",
    "Mir Ali": "Khyber Pakhtunkhwa",
    "Khurram": "Khyber Pakhtunkhwa",
    # Balochistan
    "Quetta": "Balochistan",
    "Gwadar": "Balochistan",
    "Turbat": "Balochistan",
    "Khuzdar": "Balochistan",
    "Sibi": "Balochistan",
    "Zhob": "Balochistan",
    "Loralai": "Balochistan",
    "Chaman": "Balochistan",
    "Dera Murad Jamali": "Balochistan",
    "Jaffarabad": "Balochistan",
    "Usta Muhammad": "Balochistan",
    "Hub": "Balochistan",
    "Lasbela": "Balochistan",
    "Bela": "Balochistan",
    "Panjgur": "Balochistan",
    "Kalat": "Balochistan",
    "Mastung": "Balochistan",
    "Nushki": "Balochistan",
    "Dalbandin": "Balochistan",
    "Chagai": "Balochistan",
    "Kharan": "Balochistan",
    "Washuk": "Balochistan",
    "Barkhan": "Balochistan",
    "Kohlu": "Balochistan",
    "Dera Bugti": "Balochistan",
    "Awaran": "Balochistan",
    "Musakhel": "Balochistan",
    "Sherani": "Balochistan",
    "Surab": "Balochistan",
    "Pishin": "Balochistan",
    "Qila Abdullah": "Balochistan",
    "Qila Saifullah": "Balochistan",
    "Muslim Bagh": "Balochistan",
    "Ziarat": "Balochistan",
    "Harnai": "Balochistan",
    "Duki": "Balochistan",
    "Gandawa": "Balochistan",
    "Jhal Magsi": "Balochistan",
    "Nasirabad": "Balochistan",
    "Tamboo": "Balochistan",
    "Buleda": "Balochistan",
    "Mand": "Balochistan",
    "Tump": "Balochistan",
    "Gichk": "Balochistan",
    "Ormara": "Balochistan",
    "Pasni": "Balochistan",
    "Sonmiani": "Balochistan",
    "Sui": "Balochistan",
    # Gilgit-Baltistan
    "Gilgit": "Gilgit-Baltistan",
    "Skardu": "Gilgit-Baltistan",
    "Hunza": "Gilgit-Baltistan",
    "Karimabad": "Gilgit-Baltistan",
    "Chilas": "Gilgit-Baltistan",
    "Khaplu": "Gilgit-Baltistan",
    "Astore": "Gilgit-Baltistan",
    "Gahkuch": "Gilgit-Baltistan",
    "Chalt": "Gilgit-Baltistan",
    "Nagar": "Gilgit-Baltistan",
    "Shigar": "Gilgit-Baltistan",
    "Kharmang": "Gilgit-Baltistan",
    "Danyore": "Gilgit-Baltistan",
    "Aliabad": "Gilgit-Baltistan",
    "Sust": "Gilgit-Baltistan",
    # Azad Jammu & Kashmir
    "Muzaffarabad": "Azad Jammu & Kashmir",
    "Mirpur": "Azad Jammu & Kashmir",
    "Bhimber": "Azad Jammu & Kashmir",
    "Kotli": "Azad Jammu & Kashmir",
    "Rawalakot": "Azad Jammu & Kashmir",
    "Bagh": "Azad Jammu & Kashmir",
    "Haveli": "Azad Jammu & Kashmir",
    "Neelum": "Azad Jammu & Kashmir",
    "Athmuqam": "Azad Jammu & Kashmir",
    "Sudhnoti": "Azad Jammu & Kashmir",
    "Pallandri": "Azad Jammu & Kashmir",
    "Poonch": "Azad Jammu & Kashmir",
    "Hajira": "Azad Jammu & Kashmir",
    "Samahni": "Azad Jammu & Kashmir",
    "Dadyal": "Azad Jammu & Kashmir",
    "Chakswari": "Azad Jammu & Kashmir",
    # Islamabad Capital Territory
    "Islamabad": "Islamabad Capital Territory",
}

#: Names too ambiguous to infer a location from free text ("water tank",
#: "shopping bag", "hub"). They stay in the dropdown (users pick them
#: explicitly) but never trigger automatic inference.
_AMBIGUOUS_CITIES = frozenset(
    {
        "Tank",
        "Bagh",
        "Hub",
        "Bela",
        "Mand",
        "Sui",
        "Khar",
        "Dir",
        "Hala",
        "Moro",
        "Nara",
        "Dina",
        "Sann",
    }
)


def _word_pattern(name: str) -> re.Pattern[str]:
    """Match ``name`` as whole words, case-insensitively."""
    return re.compile(r"(?<![A-Za-z])" + re.escape(name) + r"(?![A-Za-z])", re.I)


#: Longest names first so "Mirpur Khas" wins over "Mirpur" and
#: "Tando Muhammad Khan" over "Tando".
_CITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, _word_pattern(name))
    for name in sorted(
        (name for name in CITY_PROVINCE if name not in _AMBIGUOUS_CITIES),
        key=len,
        reverse=True,
    )
)

#: Longest aliases first for the same reason ("azad jammu & kashmir"
#: before "kashmir").
_PROVINCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (canonical, _word_pattern(alias))
    for alias, canonical in sorted(
        _PROVINCE_ALIASES.items(), key=lambda item: len(item[0]), reverse=True
    )
    if alias not in {"kp", "ict"}  # too short/ambiguous for free text
)


def provinces_for_filter() -> list[str]:
    """Canonical province names, in display order."""
    return list(PROVINCE_NAMES)


def all_cities() -> list[str]:
    """Every known city, in alphabetical (case-insensitive) order."""
    return sorted(CITY_PROVINCE, key=str.lower)


def cities_for_province(province: str | None) -> list[str]:
    """Known cities in ``province``, alphabetically; every city when None.

    The province is normalized first, so the aliases portals use ("KPK",
    "AJK") resolve to the canonical name. An unrecognised province
    returns an empty list rather than the whole country, so the city
    dropdown never offers a city the province filter would hide.
    """
    if not province:
        return all_cities()
    canonical = normalize_province(province)
    if canonical is None:
        return []
    return sorted(
        (city for city, home in CITY_PROVINCE.items() if home == canonical),
        key=str.lower,
    )


def normalize_province(value: str | None) -> str | None:
    """Map a stored/alias province spelling onto its canonical name.

    Exact aliases win; free text such as ``"Punjab, Pakistan"`` falls
    back to whole-word province matching so facet values fold together.
    """
    key = (value or "").strip().lower()
    canonical = _PROVINCE_ALIASES.get(key)
    if canonical:
        return canonical
    return find_province(value)


def find_city(text: str | None) -> str | None:
    """Return the first known city mentioned as a whole word, if any."""
    if not text:
        return None
    for name, pattern in _CITY_PATTERNS:
        if pattern.search(text):
            return name
    return None


def find_province(text: str | None) -> str | None:
    """Return the first province/province-alias mentioned, if any."""
    if not text:
        return None
    for canonical, pattern in _PROVINCE_PATTERNS:
        if pattern.search(text):
            return canonical
    return None


# ---------------------------------------------------------------------------
# Sector / department keyword rules (first match wins)
# ---------------------------------------------------------------------------

SECTOR_LABELS: tuple[str, ...] = (
    "IT & Telecom",
    "Construction & Works",
    "Energy & Power",
    "Water & Sanitation",
    "Health & Medical",
    "Education & Training",
    "Transport & Vehicles",
    "Agriculture & Livestock",
    "Defence & Security",
    "Consulting & Professional Services",
    "Office Supplies & Furniture",
    "Machinery & Equipment",
    "Food & Catering",
    "Textiles & Uniforms",
    "Media & Advertising",
    "Real Estate & Facilities",
    "Financial Services",
    "Environment & Climate",
    "Mining & Minerals",
    "Other",
)

#: Category labels this module can derive from the tender's own text.
#: They extend the scraped category vocabulary (which is source-specific)
#: with the business areas the browse UI asks for; an existing stored
#: category is never overwritten.
CATEGORY_LABELS: tuple[str, ...] = (
    "Equipment & IT Infrastructure",
    "Software Consultancy",
    "HR & Consultancy",
    "Security & Surveillance",
)

_CATEGORY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern, re.I))
    for label, pattern in (
        (
            "Security & Surveillance",
            r"\b(?:securit\w*|surveillance|cctv|camera|guard\w*|watchman|"
            r"security system\w*|access control|security services)\b",
        ),
        (
            "Software Consultancy",
            r"\b(?:software|web (?:site|portal|application)|web development|"
            r"app development|source code|saas|erp|software house|"
            r"software consultancy|it consultancy|it solution\w*)\b",
        ),
        (
            "HR & Consultancy",
            r"\b(?:human resource|\bhr\b|manpower|recruitment|staffing|"
            r"personnel|secondment|headhunting|outsource\w* staff|"
            r"consultancy services|consultancy firm|consulting services)\b",
        ),
        (
            "Equipment & IT Infrastructure",
            r"\b(?:it (?:equipment|infrastructure|hardware)|"
            r"information technology infrastructure|laptops?|desktops?|"
            r"computers?|computeri[sz]ed|servers?|network (?:equipment|"
            r"switches|routers)|switches and routers|printers?|scanners?|"
            r"\bups\b|data cent(?:er|re)|hardware)\b",
        ),
    )
)

_DEPARTMENT_LABELS: tuple[str, ...] = (
    "UNDP",
    "Information Technology",
    "Health",
    "Education",
    "Water & Sanitation",
    "Works & Services",
    "Energy & Power",
    "Transport",
    "Agriculture",
    "Irrigation",
    "Finance & Revenue",
    "Defence & Security",
    "Local Government",
    "Planning & Development",
    "Law & Justice",
    "Foreign Affairs",
    "Environment",
    "Housing & Urban Development",
    "Industries & Commerce",
    "Social Welfare",
    "Information & Broadcasting",
    "Mines & Minerals",
    "Labour",
    "Tourism",
    "Religious Affairs",
    "Legislature",
)

_SECTOR_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern, re.I))
    for label, pattern in (
        (
            "IT & Telecom",
            r"\b(?:information technology|ict|it services|software|hardware|"
            r"computers?|laptops?|networking|network switches?|internet|"
            r"telecom\w*|mobile phones?|data cent(?:er|re)|websites?|web portal|"
            r"digitali[sz]ation|cyber\w*|gis|mis|erp|scada|cctv)\b",
        ),
        (
            "Health & Medical",
            r"\b(?:medical|medicines?|hospitals?|health|surgical|laborator\w*|"
            r"vaccines?|ambulances?|dental|pharmaceutical\w*|drugs?)\b",
        ),
        (
            "Education & Training",
            r"\b(?:education|schools?|colleges?|universit\w*|books?|training|"
            r"scholarships?|teaching|curriculum)\b",
        ),
        (
            "Water & Sanitation",
            r"\b(?:water supply|water|sewerage|sanitation|drainage|tube ?wells?|"
            r"filtration|desalination|irrigation|canals?)\b",
        ),
        (
            "Energy & Power",
            r"\b(?:electricity|electrical|electric|power|solar|wind|turbines?|"
            r"transformers?|grid|energy|gas|lpg|petroleum|oil|diesel|"
            r"generators?|ups)\b",
        ),
        (
            "Construction & Works",
            r"\b(?:construction|civil works?|buildings?|roads?|bridges?|"
            r"culverts?|drains?|renovation|rehabilitation|repairs?|maintenance|"
            r"boundary walls?|sheds?|pavements?|plazas?|towers?|works?)\b",
        ),
        (
            "Transport & Vehicles",
            r"\b(?:vehicles?|buses?|trucks?|cars?|motorcycles?|fleet|transport|"
            r"tyres?|tires?|aviation|airports?)\b",
        ),
        (
            "Agriculture & Livestock",
            r"\b(?:agriculture|seeds?|fertilizers?|pesticides?|livestock|"
            r"veterinary|dairy|crops?|fisheries)\b",
        ),
        (
            "Defence & Security",
            r"\b(?:defence|defense|weapons?|arms|ammunition|police|army|"
            r"military|security|guards?)\b",
        ),
        (
            "Consulting & Professional Services",
            r"\b(?:consultancy|consulting|consultants?|advisory|studies|study|"
            r"feasibility|design|surveys?|research|audit|legal)\b",
        ),
        (
            "Office Supplies & Furniture",
            r"\b(?:furniture|stationery|printing|toner|paper|chairs?|tables?|"
            r"cupboards?)\b",
        ),
        (
            "Machinery & Equipment",
            r"\b(?:machinery|machines?|equipment|tools?|pumps?)\b",
        ),
        (
            "Food & Catering",
            r"\b(?:food|catering|kitchen|rations?|meals?|grocery)\b",
        ),
        (
            "Textiles & Uniforms",
            r"\b(?:textile|uniforms?|cloth|fabric|garments?)\b",
        ),
        (
            "Media & Advertising",
            r"\b(?:media|advertising|advertisements?|publicity|branding)\b",
        ),
        (
            "Real Estate & Facilities",
            r"\b(?:rent|rental|lease|property|land|accommodation|hostel)\b",
        ),
        (
            "Financial Services",
            r"\b(?:insurance|banking|financial|loans?)\b",
        ),
        (
            "Environment & Climate",
            r"\b(?:environment|climate|wildlife|forestry|conservation)\b",
        ),
        (
            "Mining & Minerals",
            r"\b(?:mining|mines?|minerals?|geological)\b",
        ),
        ("Other", r"\b(?:other|miscellaneous)\b"),
    )
)

_DEPARTMENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern, re.I))
    for label, pattern in (
        ("UNDP", r"\bundp\b|\bunited nations\b"),
        (
            "Information Technology",
            r"\b(?:information technology|it board|nadra|pta|e-government|"
            r"information & technology)\b",
        ),
        (
            "Health",
            r"\b(?:health|hospitals?|medical|dhq|thq|phc|bhu|doctors?)\b",
        ),
        (
            "Education",
            r"\b(?:education|schools?|colleges?|universit\w*|hec|"
            r"technical education)\b",
        ),
        (
            "Water & Sanitation",
            r"\b(?:water|sewerage|sanitation|wasa|drainage|"
            r"public health engineering|phe)\b",
        ),
        (
            "Works & Services",
            r"\b(?:works|services|c&w|communication|highways?|roads?|"
            r"buildings?|public works)\b",
        ),
        (
            "Energy & Power",
            r"\b(?:energy|power|electricity|wapda|lesco|gepco|iesco|fesco|"
            r"hesco|sepco|qesco|pesco|tesco|mepco|nuclear|solar)\b",
        ),
        (
            "Transport",
            r"\b(?:transport|railways?|motorway|nha|ports?|airports?|aviation)\b",
        ),
        (
            "Agriculture",
            r"\b(?:agriculture|livestock|veterinary|forests?|fisheries)\b",
        ),
        ("Irrigation", r"\b(?:irrigation|canals?)\b"),
        (
            "Finance & Revenue",
            r"\b(?:finance|treasury|accountant general|audit|revenue|tax|"
            r"excise)\b",
        ),
        (
            "Defence & Security",
            r"\b(?:defence|defense|army|ghq|navy|air force|rangers|police|"
            r"security)\b",
        ),
        (
            "Local Government",
            r"\b(?:municipal|local government|city district|union council|"
            r"tehsil|metropolitan|town committee)\b",
        ),
        ("Planning & Development", r"\b(?:planning|development authority|p&d)\b"),
        (
            "Law & Justice",
            r"\b(?:law|justice|courts?|judicial|legal)\b",
        ),
        ("Foreign Affairs", r"\b(?:foreign affairs|embassy|consulate)\b"),
        (
            "Environment",
            r"\b(?:environment|climate|epa|wildlife)\b",
        ),
        (
            "Housing & Urban Development",
            r"\b(?:housing|urban|estate|pha|development authority)\b",
        ),
        (
            "Industries & Commerce",
            r"\b(?:industries|commerce|industrial|investment|trade)\b",
        ),
        (
            "Social Welfare",
            r"\b(?:social welfare|bait-ul-mal|zakat|women development|"
            r"child protection)\b",
        ),
        (
            "Information & Broadcasting",
            r"\b(?:information|broadcasting|press|media)\b",
        ),
        ("Mines & Minerals", r"\b(?:mines|minerals|geological)\b"),
        ("Labour", r"\b(?:labour|labor|workers)\b"),
        ("Tourism", r"\b(?:tourism|tourist)\b"),
        ("Religious Affairs", r"\b(?:religious|auqaf)\b"),
        (
            "Legislature",
            r"\b(?:national assembly|provincial assembly|senate|parliament|"
            r"secretariat)\b",
        ),
    )
)


def _first_match(
    text: str | None, rules: Iterable[tuple[str, re.Pattern[str]]]
) -> str | None:
    if not text:
        return None
    for label, pattern in rules:
        if pattern.search(text):
            return label
    return None


def _clean(value: str | None) -> str:
    return (value or "").strip()


def derive_taxonomy(
    *,
    title: str | None = None,
    organization: str | None = None,
    description: str | None = None,
    location: str | None = None,
    province: str | None = None,
    sector: str | None = None,
    department: str | None = None,
    category: str | None = None,
) -> dict[str, str]:
    """Derive missing geography/sector/category fields from stated text.

    Returns only the fields that should be filled in; an existing value is
    never replaced, and an empty mapping means "nothing derivable".
    """
    title = title or ""
    organization = organization or ""
    description = description or ""
    text = " ".join(part for part in (title, organization, description) if part)

    changes: dict[str, str] = {}

    current_location = _clean(location)
    city = find_city(current_location) if current_location else None
    if not current_location:
        city = find_city(text)
        if city:
            changes["location"] = city

    if not _clean(province):
        derived_province = None
        if city:
            derived_province = CITY_PROVINCE.get(city)
        if derived_province is None:
            derived_province = find_province(text)
        if derived_province is None:
            derived_province = find_province(current_location)
        if derived_province:
            changes["province"] = derived_province

    if not _clean(sector):
        result = classify_sector(title=title, description=description)
        changes["sector"] = result.label
        changes["sector_source"] = "rule"
        changes["sector_confidence"] = result.confidence  # type: ignore[assignment]

    if not _clean(department):
        derived_department = _first_match(organization, _DEPARTMENT_RULES)
        if derived_department is None:
            derived_department = _first_match(text, _DEPARTMENT_RULES)
        if derived_department:
            changes["department"] = derived_department

    if not _clean(category):
        derived_category = _first_match(text, _CATEGORY_RULES)
        if derived_category:
            changes["category"] = derived_category

    return changes


def enrich_taxonomy(opportunity: "NormalizedOpportunity") -> "NormalizedOpportunity":
    """Return ``opportunity`` with taxonomy fields derived from its subject.

    The sector always comes from :func:`classify_sector` (title + subject
    description; the buyer is never the main signal). Adapter-supplied
    geography is kept; missing city/province/department/category are
    filled as before.
    """
    changes: dict[str, Any] = derive_taxonomy(
        title=opportunity.title,
        organization=opportunity.organization,
        description=opportunity.description,
        location=opportunity.location,
        province=opportunity.province,
        sector=opportunity.sector,
        department=opportunity.department,
        category=opportunity.category,
    )
    result = classify_sector(
        title=opportunity.title, description=opportunity.description
    )
    changes["sector"] = result.label
    changes["sector_source"] = "rule"
    changes["sector_confidence"] = result.confidence
    current = opportunity.model_dump(
        include={"sector", "sector_source", "sector_confidence"}
    )
    if all(current.get(key) == value for key, value in (
        ("sector", changes["sector"]),
        ("sector_source", changes["sector_source"]),
        ("sector_confidence", changes["sector_confidence"]),
    )):
        changes.pop("sector")
        changes.pop("sector_source")
        changes.pop("sector_confidence")
    if not changes:
        return opportunity
    return opportunity.model_copy(update=changes)


# ---------------------------------------------------------------------------
# Subject-based industry classification (A4)
# ---------------------------------------------------------------------------
#
# The sector is decided by what is being bought (title + items/scope +
# description), never by who buys it. An IT purchase by a health programme
# is IT & Telecom; a vehicle repair for a telecom company is Transport.
# Every rule lives here as data so a correction is a one-line change and
# ``classify_sector`` stays the only place that applies it.

#: IT include rules: (weight, pattern). Strong, unambiguous IT subjects
#: carry weight 3; supporting words carry weight 2 so a generic sentence
#: alone cannot win.
_IT_INCLUDE_RULES: tuple[tuple[int, str], ...] = tuple(
    (weight, pattern)
    for weight, pattern in (
        (3, r"\bsoftware\b"),
        (3, r"\bsoftware development\b|\bsource code\b"),
        (3, r"\bwebsite\b|\bweb portal\b|\bweb application\b|\bmobile app\b"),
        (3, r"\bdata cent(?:er|re)\b|\bcloud (?:services|computing)\b"),
        (3, r"\bcyber ?security\b|\bcyber security\b|\bpenetration test\b"),
        (3, r"\bnetwork (?:equipment|switches?|routers?|firewall)\b"),
        (3, r"\bfibre optic\b|\bfiber optic\b|\bbroadband\b|\btelecom\b"),
        (3, r"\bsatellite\b|\bvideo conferencing\b|\bsms gateway\b"),
        (3, r"\bmessaging platform\b|\bhelpdesk\b|\bit support\b"),
        (3, r"\bgeographic information system\b|\brecords management\b"),
        (3, r"\belectronic security system\b"),
        (3, r"\bservers?\b|\bstorage (?:area|array|system)\b|\bdata storage\b"),
        (3, r"\bcomputers?\b|\blaptops?\b|\bdesktops?\b|\bworkstations?\b"),
        (3, r"\bprinters?\b|\bscanners?\b|\bphotocopiers?\b"),
        (3, r"\bcctv\b|\baccess control system\b|\bvideo surveillance\b"),
        (3, r"\benterprise resource planning\b|\berp system\b|\berp software\b"),
        (3, r"\bit (?:consulting|consultancy|audit|training)\b"),
        (2, r"\binformation technology\b|\bict (?:services|equipment|infrastructure)\b"),
        (2, r"\bnetworking\b|\bnetwork infrastructure\b|\bwide area network\b"),
        (2, r"\bdomain name\b|\bhosting\b|\bemail server\b"),
        (2, r"\bdatabase\b|\bdata entry\b|\bdigitisation\b|\bdigitization\b"),
        (2, r"\bgis\b|\bmis\b|\bdashboard\b|\bapi integration\b"),
        (3, r"\bmobile phones?\b|\bsmartphones?\b|\btablets?\b"),
        (2, r"\bups\b|\buninterruptible power supply\b"),
        (2, r"\bit equipment\b|\bit hardware\b|\bit infrastructure\b"),
    )
)

#: IT exclusion rules: subjects that are explicitly NOT IT & Telecom even
#: when a weak IT word appears nearby. Each hit cancels 4 points, so a
#: single strong IT subject still wins (IT bought by a hospital stays IT),
#: while a vehicle/construction/furniture subject cannot.
_IT_EXCLUDE_RULES: tuple[str, ...] = (
    r"\btyres?\b|\btires?\b",
    r"\bvehicles?\b|\bbuses?\b|\btrucks?\b|\bcars?\b|\bmotorcycles?\b",
    r"\bvehicle (?:repair|maintenance|servicing)\b",
    r"\bconstruction\b|\bcivil works?\b|\bboundary walls?\b",
    r"\broads?\b|\bhighways?\b|\bbridges?\b|\bculverts?\b",
    r"\bbuildings?\b|\brenovation\b|\brehabilitation\b",
    r"\bfurniture\b|\bchairs?\b|\btables?\b|\bcupboards?\b",
    r"\bstationery\b|\btoner\b|\bcartridges?\b",
    r"\bcomputer stationery\b|\bprinter toner\b",
    r"\bgenerators?\b|\btransformers?\b|\belectrical works?\b",
    r"\bsolar\b|\bstreet lights?\b|\benergy\b",
    r"\bmedical\b|\bmedicines?\b|\bhospitals?\b|\blaborator\w*\b",
    r"\badvocacy\b|\bcampaigns?\b|\bcommunication campaign\b",
    r"\bmedia\b|\badvertis\w*\b|\bpublicity\b",
    r"\bhardware material\b",
    r"\bnetwork of roads?\b",
    r"\bsecurity guards?\b|\bwatchmen?\b",
    r"\birrigation\b|\bwater supply\b|\bsewerage\b",
)

#: Include rules for the other industries, scored 2 per distinct match.
#: Words are specific enough that a passing mention does not decide.
_OTHER_INDUSTRY_RULES: dict[str, tuple[str, ...]] = {
    "Health & Medical": (
        r"\bmedical\b", r"\bmedicines?\b", r"\bhospitals?\b", r"\bsurgical\b",
        r"\bvaccines?\b", r"\bvaccination\b", r"\bimmuni[sz]ation\b",
        r"\bambulances?\b", r"\bdental\b", r"\bpharmaceutical\w*\b",
        r"\blaboratory\b", r"\bhealth\b",
    ),
    "Construction & Works": (
        r"\bconstruction\b", r"\bcivil works?\b", r"\bbuildings?\b", r"\broads?\b",
        r"\bbridges?\b", r"\bculverts?\b", r"\brenovation\b", r"\brehabilitation\b",
        r"\bboundary walls?\b", r"\bpavements?\b", r"\bplazas?\b", r"\btowers?\b",
    ),
    "Transport & Vehicles": (
        r"\bvehicles?\b", r"\bbuses?\b", r"\btrucks?\b", r"\bcars?\b",
        r"\bmotorcycles?\b", r"\bfleet\b", r"\btransport\b", r"\btyres?\b",
        r"\btires?\b", r"\baviation\b", r"\bairports?\b",
    ),
    "Energy & Power": (
        r"\belectricity\b", r"\belectrical\b", r"\bpower\b", r"\bsolar\b",
        r"\bwind\b", r"\bturbines?\b", r"\btransformers?\b", r"\bgenerators?\b",
        r"\bgrid\b", r"\benergy\b", r"\bpetroleum\b", r"\bdiesel\b",
    ),
    "Water & Sanitation": (
        r"\bwater supply\b", r"\bwater\b", r"\bsewerage\b", r"\bsanitation\b",
        r"\bdrainage\b", r"\btube ?wells?\b", r"\birrigation\b", r"\bcanals?\b",
    ),
    "Education & Training": (
        r"\beducation\b", r"\bschools?\b", r"\bcolleges?\b", r"\buniversit\w*\b",
        r"\bbooks?\b", r"\bscholarships?\b", r"\bcurriculum\b", r"\bvocation\w*\b",
    ),
    "Agriculture & Livestock": (
        r"\bagriculture\b", r"\bseeds?\b", r"\bfertilizers?\b", r"\bpesticides?\b",
        r"\blivestock\b", r"\blivestock (?:vaccination|health|feed) services?\b",
        r"\bveterinary\b", r"\bdairy\b", r"\bfisheries\b",
    ),
    "Defence & Security": (
        r"\bdefence\b", r"\bdefense\b", r"\bammunition\b", r"\bweapons?\b",
        r"\bpolice\b", r"\bmilitary\b", r"\bsecurity guards?\b", r"\bsecurity\b",
    ),
    "Consulting & Professional Services": (
        r"\bconsultancy\b", r"\bconsulting\b", r"\bconsultants?\b", r"\bfeasibility\b",
        r"\bdesign\b", r"\bsurveys?\b", r"\bresearch\b", r"\baudit\b",
    ),
    "Office Supplies & Furniture": (
        r"\bfurniture\b", r"\bstationery\b", r"\btoner\b", r"\bcartridges?\b",
        r"\bchairs?\b", r"\btables?\b", r"\bcupboards?\b",
    ),
    "Machinery & Equipment": (
        r"\bmachinery\b", r"\bmachines?\b", r"\btools?\b", r"\bpumps?\b",
    ),
    "Food & Catering": (
        r"\bfood\b", r"\bcatering\b", r"\bkitchen\b", r"\brations?\b",
        r"\bmeals?\b", r"\bgrocery\b",
    ),
    "Textiles & Uniforms": (
        r"\btextile\b", r"\buniforms?\b", r"\bcloth\b", r"\bfabric\b",
        r"\bgarments?\b",
    ),
    "Media & Advertising": (
        r"\bmedia\b", r"\badvertising\b", r"\badvertisements?\b", r"\bpublicity\b",
        r"\badvocacy\b", r"\bcampaigns?\b",
    ),
    "Real Estate & Facilities": (
        r"\brent\b", r"\brental\b", r"\blease\b", r"\baccommodation\b",
        r"\bhostel\b",
    ),
    "Financial Services": (
        r"\binsurance\b", r"\bbanking\b", r"\bfinancial\b", r"\bloans?\b",
    ),
    "Environment & Climate": (
        r"\benvironment\b", r"\bclimate\b", r"\bwildlife\b", r"\bforestry\b",
        r"\bconservation\b",
    ),
    "Mining & Minerals": (
        r"\bmining\b", r"\bmines?\b", r"\bminerals?\b", r"\bgeological\b",
    ),
}

_IT_RULES = tuple(
    (weight, re.compile(pattern, re.I)) for weight, pattern in _IT_INCLUDE_RULES
)
_IT_EXCLUSIONS = tuple(re.compile(pattern, re.I) for pattern in _IT_EXCLUDE_RULES)
_OTHER_RULES: dict[str, tuple[re.Pattern[str], ...]] = {
    label: tuple(re.compile(pattern, re.I) for pattern in patterns)
    for label, patterns in _OTHER_INDUSTRY_RULES.items()
}


def _distinct_matches(patterns: Iterable[re.Pattern[str]], text: str) -> int:
    return sum(1 for pattern in patterns if pattern.search(text))


@dataclass(frozen=True)
class SectorResult:
    """One classification answer with its provenance and score."""

    label: str
    secondary: str | None
    source: str
    score: int
    confidence: float = 0.0


def classify_sector(
    *,
    title: str | None = None,
    items: str | None = None,
    description: str | None = None,
) -> SectorResult:
    """Classify a tender by its subject (title + items + description).

    The buyer is not a parameter on purpose: a telecom company buying
    vehicles is Transport & Vehicles, and a hospital buying servers is
    IT & Telecom. Returns ``Other`` when no rule is satisfied, with
    ``source="rule"``. A rule-assigned label is always explainable by the
    matched words, which is why the whole table is data at the top of
    this section.
    """
    text = " ".join(part for part in (title, items, description) if part)
    if not text.strip():
        return SectorResult("Other", None, "rule", 0)

    # Count distinct words matched by each IT rule (capped at 3 per rule)
    # so "printers and scanners" or "digitisation ... data entry" score
    # both subjects while one passing word stays weak.
    it_score = sum(
        weight * min(len(pattern.findall(text)), 3)
        for weight, pattern in _IT_RULES
    )
    if it_score:
        # A strong IT subject (two clear terms, raw score >= 6) survives
        # the word "hospital" or "school" in the buyer's programme name;
        # a weak one (a single passing IT word) does not survive an
        # explicit non-IT subject such as tyres or furniture.
        veto = 0 if it_score >= 6 else 4
        it_score -= veto * _distinct_matches(_IT_EXCLUSIONS, text)

    scores: dict[str, int] = {"IT & Telecom": it_score}
    for label, patterns in _OTHER_RULES.items():
        matched = _distinct_matches(patterns, text)
        if matched:
            scores[label] = matched * 3

    # Low-confidence rule hits fall back to "Other" instead of a wrong
    # label: one weak IT word (e.g. a single "ups") is not enough, while a
    # single specific keyword from another industry (weight 3) is.
    ordered = [label for label in SECTOR_LABELS if label in scores]
    ordered.sort(key=lambda label: (-scores[label], SECTOR_LABELS.index(label)))
    best = ordered[0] if ordered else None
    if best is None or scores[best] < 3 or best == "Other":
        return SectorResult("Other", None, "rule", 0, 0.0)
    confidence = round(min(1.0, scores[best] / 6.0), 2)
    second = next(
        (
            label
            for label in ordered[1:]
            if scores[label] >= 3 and scores[label] < scores[best] - 1
        ),
        None,
    )
    return SectorResult(best, second, "rule", scores[best], confidence)


def reclassify(storage: Any) -> dict[str, int]:
    """Re-run the subject classifier over every stored opportunity.

    Writes ``sector``, the optional ``secondary_sector`` and
    ``sector_source = "rule"``. A row whose sector was set by a user
    correction (``sector_source = "user"``) is left alone, because a
    correction always overrides the rule for that tender.
    """
    stats = {"updated": 0, "unchanged": 0, "user_kept": 0, "other": 0}
    for row in storage.iter_taxonomy_rows():
        if (row.get("sector_source") or "") == "user":
            stats["user_kept"] += 1
            continue
        result = classify_sector(
            title=row.get("title"), description=row.get("description")
        )
        if result.label == "Other":
            stats["other"] += 1
        values: dict[str, Any] = {
            "sector": result.label,
            "sector_source": "rule",
            "sector_confidence": result.confidence,
        }
        if result.secondary:
            values["secondary_sector"] = result.secondary
        if (
            row.get("sector") == result.label
            and (row.get("secondary_sector") or None) == result.secondary
            and row.get("sector_source") == "rule"
        ):
            stats["unchanged"] += 1
            continue
        storage.set_taxonomy(int(row["id"]), values)
        stats["updated"] += 1
    return stats


def backfill(storage: Any) -> int:
    """Fill taxonomy fields on already-stored opportunities.

    Used by the ``--backfill-taxonomy`` CLI mode so an existing database
    (collected before the fields existed) gains city/province/sector/
    department values without re-fetching any source. Returns the number
    of rows that received at least one value.
    """
    updated = 0
    for row in storage.iter_taxonomy_rows():
        changes = derive_taxonomy(
            title=row.get("title"),
            organization=row.get("organization"),
            description=row.get("description"),
            location=row.get("location"),
            province=row.get("province"),
            sector=row.get("sector"),
            department=row.get("department"),
            category=row.get("category"),
        )
        if not changes:
            continue
        storage.set_taxonomy(int(row["id"]), changes)
        updated += 1
    return updated
