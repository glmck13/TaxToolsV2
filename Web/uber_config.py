import os

_DEFAULTS = {
    # Core Paths & Tax Year
    "DOCUMENT_ROOT": "",
    "UBER_DB_PATH": "",
    "DEFAULT_TAX_YEAR": "",

    # SharePoint & Microsoft Graph
    "SP_MOUNT_ROOT": "/var/www/SharePoint/Company",
    "SP_SITE_URL": "https://tarrantadvisors.sharepoint.com/sites/Company",
    "SP_DRIVE_ID": "",
    "SP_ALTSITE_URL": "https://tarrantadvisors.sharepoint.com/sites/TarrantAdvisorsShare",
    "SP_ALTDRIVE_ID": "",
    "M365_GRAPH_TOKEN": "",

    # Azure AI Services
    "AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT": "",
    "AZURE_DOCUMENT_INTELLIGENCE_KEY": "",
    "AZURE_OPENAI_ENDPOINT": "",
    "AZURE_OPENAI_API_KEY": "",
    "AZURE_OPENAI_DEPLOYMENT_NAME": "gpt-6-sol",
}

for _k, _v in _DEFAULTS.items():
    if _v and not os.environ.get(_k):
        os.environ[_k] = _v
