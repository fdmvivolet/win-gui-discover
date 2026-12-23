"""MVP App Capability Map layer built on top of win-ssh-gui."""

from .backend import CallbackBackend, CoordinatedBackend, GuiBackend, MockGuiBackend, StdioMcpBackend
from .concurrency import (
    EXCLUSIVE_TOOLS,
    PARALLEL_SAFE_TOOLS,
    ConcurrencyCoordinator,
    LockTimeoutError,
    classify_operation,
)
from .discover import win_gui_discover
from .macro import MacroCompileError, compile_macro, win_gui_run_macro
from .menu_parser import deduplicate_hotkeys, extract_mnemonic, normalize_access_key, normalize_shortcut, parse_menu_label
from .models import (
    DEFAULT_ANCHOR_FALLBACK_ORDER,
    PACKAGE_VERSION,
    PROFILE_SCHEMA_VERSION,
    normalize_process_name,
    slugify_action_name,
)
from .safety import (
    DANGEROUS_HOTKEYS,
    DEFAULT_DESTRUCTIVE_PATTERNS,
    SafetyVerdict,
    check_dangerous_hotkey,
    check_destructive_label,
    redact_user_path,
    sanitize_untrusted_text,
)
from .schema import (
    DEFAULT_PROFILES_DIR,
    DEFAULT_SCHEMA_PATH,
    list_profiles,
    load_profile,
    load_schema,
    merge_profiles,
    profile_filename,
    profile_path_for,
    query_profile,
    save_profile,
    validate_profile,
)

__all__ = [
    "CallbackBackend",
    "ConcurrencyCoordinator",
    "CoordinatedBackend",
    "DANGEROUS_HOTKEYS",
    "DEFAULT_ANCHOR_FALLBACK_ORDER",
    "DEFAULT_DESTRUCTIVE_PATTERNS",
    "DEFAULT_PROFILES_DIR",
    "DEFAULT_SCHEMA_PATH",
    "EXCLUSIVE_TOOLS",
    "GuiBackend",
    "LockTimeoutError",
    "MacroCompileError",
    "MockGuiBackend",
    "PACKAGE_VERSION",
    "PARALLEL_SAFE_TOOLS",
    "PROFILE_SCHEMA_VERSION",
    "SafetyVerdict",
    "StdioMcpBackend",
    "check_dangerous_hotkey",
    "check_destructive_label",
    "classify_operation",
    "compile_macro",
    "deduplicate_hotkeys",
    "extract_mnemonic",
    "list_profiles",
    "load_profile",
    "load_schema",
    "merge_profiles",
    "normalize_access_key",
    "normalize_process_name",
    "normalize_shortcut",
    "parse_menu_label",
    "profile_filename",
    "profile_path_for",
    "query_profile",
    "redact_user_path",
    "sanitize_untrusted_text",
    "save_profile",
    "slugify_action_name",
    "validate_profile",
    "win_gui_discover",
    "win_gui_run_macro",
]
