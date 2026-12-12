"""Sales & High-Net-Worth Social Inquiry Workspace core package."""

from .assist import (
    REPLY_LANGUAGES,
    REPLY_SCENARIOS,
    fill_reply_to_window,
    generate_reply_draft,
    open_lead_chat,
)
from .intake import (
    import_from_scraper_job,
    import_leads_csv,
    list_scraper_jobs_for_sales,
    parse_lead_text,
    scan_window_for_leads,
    score_high_value_tier,
)
from .store import (
    SALES_CHANNELS,
    SALES_STAGES,
    SALES_TIERS,
    add_activity,
    compute_dedupe_keys,
    create_lead,
    delete_lead,
    export_leads_csv,
    find_conflicts_for_keys,
    get_lead,
    list_leads,
    update_lead,
)

__all__ = [
    "REPLY_LANGUAGES",
    "REPLY_SCENARIOS",
    "SALES_CHANNELS",
    "SALES_STAGES",
    "SALES_TIERS",
    "add_activity",
    "compute_dedupe_keys",
    "create_lead",
    "delete_lead",
    "export_leads_csv",
    "fill_reply_to_window",
    "find_conflicts_for_keys",
    "generate_reply_draft",
    "get_lead",
    "import_from_scraper_job",
    "import_leads_csv",
    "list_leads",
    "list_scraper_jobs_for_sales",
    "open_lead_chat",
    "parse_lead_text",
    "scan_window_for_leads",
    "score_high_value_tier",
    "update_lead",
]
