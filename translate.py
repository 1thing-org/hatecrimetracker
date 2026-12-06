from firestore.incidents import (upsert_incident)
from google.cloud import translate
import google.auth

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
PROJECT_ID= get_current_project_id_auth()  #'hate-crime-tracker'
PARENT = f"projects/{PROJECT_ID}/locations/{LOCATION}"
BATCH_SIZE=50

print("Current project id:", PROJECT_ID)

def translate_batch(batch, target_lang):
    if len(batch) == 0:
        return
    translated_batch = []
    for incident in batch:
        if "title" in incident:
            translated_batch.append(incident['title']) #append title for translation if it exists
        translated_batch.append(incident['abstract'])
    response = translate_api_client.translate_text(
            parent = PARENT,
            contents = translated_batch,
            mime_type = 'text/plain',  # mime types: text/plain, text/html
            source_language_code = 'en-US',
            target_language_code = target_lang
    )
    if len(response.translations) != len(translated_batch):
        raise SystemError('Translation result count {0} does not match original {1}'
            .format(len(response.translations), len(translated_batch)))

    idxResult = 0
    for i in range(len(batch)):
        if "title" in incident: #title may not exist
            if batch[i].get('title_translate') is None:
                batch[i]['title_translate'] = {}
            batch[i]['title_translate'].update({
                target_lang: response.translations[idxResult].translated_text
            })
            idxResult+=1   
        
        if batch[i].get('abstract_translate') is None:
            batch[i]['abstract_translate'] = {}
        batch[i]['abstract_translate'].update({
            target_lang: response.translations[idxResult].translated_text
        })
        idxResult+=1
    return batch

def save_batch(batch):
    for incident in batch:
        upsert_incident(incident)

#translate and save batch of incidents if the given language does not exist
# do not translate en or en_US
def translate_incidents(incidents, target_lang):
    if target_lang == 'en' or target_lang == 'en_US':
        return incidents
    batch = []
    for incident in incidents:
        # check if the target language exists
        if incident.get('title_translate', None) and incident.get('title_translate', {}).get(target_lang) is not None:
            continue
        batch.append(incident)
        if len(batch) >= BATCH_SIZE:
            batch = translate_batch(batch, target_lang)
            save_batch(batch)
            batch = []
    if len(batch) > 0:
        batch = translate_batch(batch, target_lang)
        save_batch(batch)
    return incidents #when translate batchs, incidents in incidents should be updated too

def clean_unused_translation(orig_incidents, target_lang):
    is_en = target_lang == 'en' or target_lang == 'en_US'
    cleaned_incidents = []
    for orig_incident in orig_incidents:
        incident = orig_incident.copy()
        if is_en:
            incident.pop('title_translate', None)
            incident.pop('abstract_translate', None)
        else:
            for field in ('title_translate', 'abstract_translate'):
                translations = incident.get(field)
                translated_val = translations.get(target_lang) if isinstance(translations, dict) else None
                if translated_val:
                    incident[field] = {target_lang: translated_val}
                else:
                    incident.pop(field, None)
        cleaned_incidents.append(incident)
    return cleaned_incidents