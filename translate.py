from firestore.incidents import get_incident_by_id, upsert_incident
from google.cloud import translate
import google.auth


# Canonical non-English language codes shared across web & mobile apps.
SUPPORTED_TRANSLATE_LANGUAGES = (
    "zh-CN",
    "zh-TW",
    "ja",
    "ko",
    "hi",
    "si",
    "my-MM",
    "th",
    "km",
    "mn",
    "vi",
    "fil",
    "bn",
)

_SUPPORTED_LOWER = {code.lower(): code for code in SUPPORTED_TRANSLATE_LANGUAGES}

_LANG_ALIASES = {
    "en": "en",
    "en-us": "en",
    "en-gb": "en",
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-sg": "zh-CN",
    "zh-hans": "zh-CN",
    "zh-tw": "zh-TW",
    "zh-hk": "zh-TW",
    "zh-mo": "zh-TW",
    "zh-hant": "zh-TW",
    "tl": "fil",
    "my": "my-MM",
}


def normalize_lang(lang) -> str:
    """Normalize a locale/language tag to a canonical backend code (e.g. 'en', 'zh-CN')."""
    if not lang or not isinstance(lang, str):
        return "en"
    cleaned = lang.strip().replace("_", "-")
    if not cleaned:
        return "en"
    lower = cleaned.lower()
    if lower in _LANG_ALIASES:
        return _LANG_ALIASES[lower]
    if lower in _SUPPORTED_LOWER:
        return _SUPPORTED_LOWER[lower]
    if lower.startswith("en-"):
        return "en"
    if lower.startswith("zh-hans"):
        return "zh-CN"
    if lower.startswith("zh-hant") or lower.startswith("zh-hk") or lower.startswith("zh-tw") or lower.startswith("zh-mo"):
        return "zh-TW"
    base = lower.split("-", 1)[0]
    if base in _LANG_ALIASES:
        return _LANG_ALIASES[base]
    if base in _SUPPORTED_LOWER:
        return _SUPPORTED_LOWER[base]
    return cleaned


def is_english(lang) -> bool:
    return normalize_lang(lang) == "en"


def get_current_project_id_auth():
    """
    Returns the Project ID inferred from the environment using google-auth.
    This works across App Engine, Cloud Functions, and Cloud Run.
    """
    try:
        # This function looks up the default credentials and project ID
        # based on the environment where the code is executing.
        credentials, project_id = google.auth.default()

        return project_id
    except Exception as e:
        # This usually occurs if running locally without proper authentication
        # (e.g., no GOOGLE_APPLICATION_CREDENTIALS set).
        print(f"Error determining Project ID: {e}")
        return None


translate_api_client = translate.TranslationServiceClient()
LOCATION = "global"
PROJECT_ID = get_current_project_id_auth()  # 'hate-crime-tracker'
PARENT = f"projects/{PROJECT_ID}/locations/{LOCATION}"
BATCH_SIZE = 20
# Cloud Translate v3 translate_text enforces a 30,720 codepoint limit per request.
# Keeping each batch under 15,000 characters avoids 400 InvalidArgument errors
# when translating many incidents at once (e.g. first load in ja/ko).
MAX_BATCH_CHARS = 15000

print("Current project id:", PROJECT_ID)


def _needs_translation(incident: dict, target_lang: str) -> bool:
    title = incident.get("title")
    abstract = incident.get("abstract")
    if title:
        title_tr = incident.get("title_translate")
        if not isinstance(title_tr, dict) or not title_tr.get(target_lang):
            return True
    if abstract:
        abstract_tr = incident.get("abstract_translate")
        if not isinstance(abstract_tr, dict) or not abstract_tr.get(target_lang):
            return True
    return False


def _incident_char_count(incident: dict) -> int:
    total = 0
    if incident.get("title"):
        total += len(str(incident["title"]))
    if incident.get("abstract"):
        total += len(str(incident["abstract"]))
    return total


def translate_batch(batch, target_lang):
    if not batch:
        return batch
    target_lang = normalize_lang(target_lang)
    if target_lang == "en":
        return batch

    contents = []
    # Track (incident_index, field_name) for every string sent to Cloud Translate
    slots = []
    for i, incident in enumerate(batch):
        title = incident.get("title")
        if title:
            contents.append(str(title))
            slots.append((i, "title_translate"))
        abstract = incident.get("abstract")
        if abstract:
            contents.append(str(abstract))
            slots.append((i, "abstract_translate"))

    if not contents:
        return batch

    response = translate_api_client.translate_text(
        parent=PARENT,
        contents=contents,
        mime_type="text/plain",  # mime types: text/plain, text/html
        source_language_code="en-US",
        target_language_code=target_lang,
    )
    if len(response.translations) != len(contents):
        raise SystemError(
            "Translation result count {0} does not match original {1}".format(
                len(response.translations), len(contents)
            )
        )

    for (idx, field_name), translation in zip(slots, response.translations):
        if not isinstance(batch[idx].get(field_name), dict):
            batch[idx][field_name] = {}
        batch[idx][field_name][target_lang] = translation.translated_text

    return batch


def save_batch(batch):
    for incident in batch:
        upsert_incident(incident)


def _flush_translation_batch(batch, target_lang):
    if not batch:
        return
    try:
        translated = translate_batch(batch, target_lang)
        save_batch(translated)
    except Exception as e:
        print(f"Failed to translate batch of {len(batch)} incidents to {target_lang}: {e}")


# translate and save batch of incidents if the given language does not exist
# do not translate en or en_US
def translate_incidents(incidents, target_lang):
    target_lang = normalize_lang(target_lang)
    if target_lang == "en":
        return incidents
    batch = []
    batch_chars = 0
    for incident in incidents:
        if not _needs_translation(incident, target_lang):
            continue
        inc_chars = _incident_char_count(incident)
        if batch and (
            len(batch) >= BATCH_SIZE or batch_chars + inc_chars > MAX_BATCH_CHARS
        ):
            _flush_translation_batch(batch, target_lang)
            batch = []
            batch_chars = 0
        batch.append(incident)
        batch_chars += inc_chars
    if batch:
        _flush_translation_batch(batch, target_lang)
    return incidents  # when translate batchs, incidents in incidents should be updated too


def translate_incident_by_id(incident_id: str, target_langs=None) -> bool:
    """Translate a single incident into all target languages (default: all
    supported non-English languages) and persist once if any translations were
    added. Returns True if translations were updated.
    """
    incident, code = get_incident_by_id(incident_id)
    if code != 200 or not isinstance(incident, dict):
        return False

    langs = target_langs if target_langs is not None else SUPPORTED_TRANSLATE_LANGUAGES
    updated = False
    for raw_lang in langs:
        lang = normalize_lang(raw_lang)
        if lang == "en" or not _needs_translation(incident, lang):
            continue
        try:
            translate_batch([incident], lang)
            updated = True
        except Exception as e:
            print(f"Failed to translate incident {incident_id} to {lang}: {e}")

    if updated:
        upsert_incident(incident)
    return updated


def clean_unused_translation(orig_incidents, target_lang):
    target_lang = normalize_lang(target_lang)
    is_en = target_lang == "en"
    cleaned_incidents = []
    for orig_incident in orig_incidents:
        incident = orig_incident.copy()
        if is_en:
            incident.pop("title_translate", None)
            incident.pop("abstract_translate", None)
        else:
            for field in ("title_translate", "abstract_translate"):
                translations = incident.get(field)
                translated_val = (
                    translations.get(target_lang)
                    if isinstance(translations, dict)
                    else None
                )
                if translated_val:
                    incident[field] = {target_lang: translated_val}
                else:
                    incident.pop(field, None)
        cleaned_incidents.append(incident)
    return cleaned_incidents