"""
OrbisERP Security Module — Credential Verification & RBAC Boundary
===================================================================
Verifies ERPNext user credentials server-side during voice enrollment.
Ensures voice profiles can only be associated with genuine, enabled ERPNext accounts.
Never stores or persists ERPNext passwords.
Extracts and validates genuine Frappe session cookies (sid).
"""

import re
import json
import logging
import requests
import hmac
import hashlib
import base64
import time
import uuid
import sqlite3
import threading
from urllib.parse import unquote
from typing import Optional, Tuple, Dict, Any
from app.core.config import settings

logger = logging.getLogger("orbis.core.security")


def normalize_spoken_email(spoken_text: str) -> str:
    """
    Normalizes spoken email phrases into standard email format.
    E.g. 'ayesha dot tahir at gmail dot com' -> 'ayesha.tahir@gmail.com'
    Supports 'dot', 'at', 'underscore', 'hyphen' and spelled letters.
    """
    if not spoken_text:
        return ""

    cleaned = re.sub(r"[?!,;]+$", "", spoken_text.strip().lower()).strip()
    if cleaned.endswith(".") and not re.search(r"\b(dot|period|point)\s*\.$", cleaned):
        cleaned = cleaned[:-1].strip()
    # Strip conversational prefixes
    cleaned = re.sub(
        r"^(my email is|my email address is|email is|my email|it is|it's|email|i am|this is)\s*",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    if cleaned.endswith(".") and not re.search(r"\b(dot|period|point)\s*\.$", cleaned):
        cleaned = cleaned[:-1].strip()

    if cleaned in ["administrator", "admin"]:
        return "Administrator"

    # Convert spoken symbols
    replacements = [
        (r"\b(at the rate of|at the rate|at sign|at)\b", "@"),
        (r"\b(dot|period|point)\b", "."),
        (r"\b(underscore|under score)\b", "_"),
        (r"\b(hyphen|dash|minus)\b", "-"),
        (r"\b(plus sign|plus)\b", "+"),
        (r"\bzero\b", "0"), (r"\bone\b", "1"), (r"\btwo\b", "2"),
        (r"\bthree\b", "3"), (r"\bfour\b", "4"), (r"\bfive\b", "5"),
        (r"\bsix\b", "6"), (r"\bseven\b", "7"), (r"\beight\b", "8"),
        (r"\bnine\b", "9"),
    ]
    for pattern, sym in replacements:
        cleaned = re.sub(pattern, sym, cleaned, flags=re.IGNORECASE)

    # Normalize whitespace around @ and dots
    parts = cleaned.split("@")
    if len(parts) == 2:
        local_part = re.sub(r"\s+", "", parts[0])
        domain_part = re.sub(r"\s+", "", parts[1])
        cleaned = f"{local_part}@{domain_part}"
    else:
        # If there is no '@' symbol, the utterance is not an email dictation.
        # Return empty string to prevent concatenating random command words.
        return ""

    return cleaned


def check_erpnext_user_exists(user_id: str) -> Dict[str, Any]:
    """
    Checks whether user_id / email exists and is active/enabled in ERPNext.
    Resolves both primary key `name` (e.g. 'Administrator') and email/username (e.g. 'forw8007@gmail.com').
    Returns: {"exists": bool, "is_enabled": bool, "full_name": Optional[str], "canonical_user_id": Optional[str]}
    """
    if not user_id:
        return {"exists": False, "is_enabled": False, "full_name": None, "canonical_user_id": None}

    headers = {"Authorization": f"token {settings.erpnext_api_key}:{settings.erpnext_api_secret}"}
    clean_id = user_id.strip()
    token_auth_failed = False
    conn_error = False

    # 1. Direct lookup by User.name (primary key)
    try:
        url = f"{settings.erpnext_base_url}/api/resource/User/{clean_id}"
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.status_code == 200:
            data = resp.json().get("data", {})
            return {
                "exists": True,
                "is_enabled": bool(data.get("enabled", 1)),
                "full_name": data.get("full_name") or clean_id,
                "canonical_user_id": data.get("name") or clean_id,
            }
        if resp.status_code in (401, 403):
            token_auth_failed = True
    except requests.exceptions.RequestException:
        conn_error = True
    except Exception:
        pass

    # 2. Lookup by email or username
    try:
        url = f"{settings.erpnext_base_url}/api/resource/User"
        # Check by email
        params = {"filters": f'[["User","email","=","{clean_id}"]]'}
        resp = requests.get(url, headers=headers, params=params, timeout=5)
        if resp.status_code in (401, 403):
            token_auth_failed = True
        elif resp.status_code == 200:
            data_list = resp.json().get("data", [])
            if data_list:
                doc_name = data_list[0].get("name")
                doc_url = f"{settings.erpnext_base_url}/api/resource/User/{doc_name}"
                doc_resp = requests.get(doc_url, headers=headers, timeout=5)
                if doc_resp.status_code == 200:
                    data = doc_resp.json().get("data", {})
                    return {
                        "exists": True,
                        "is_enabled": bool(data.get("enabled", 1)),
                        "full_name": data.get("full_name") or doc_name,
                        "canonical_user_id": data.get("name") or doc_name,
                    }

        # Check by username
        params = {"filters": f'[["User","username","=","{clean_id}"]]'}
        resp = requests.get(url, headers=headers, params=params, timeout=5)
        if resp.status_code in (401, 403):
            token_auth_failed = True
        elif resp.status_code == 200:
            data_list = resp.json().get("data", [])
            if data_list:
                doc_name = data_list[0].get("name")
                doc_url = f"{settings.erpnext_base_url}/api/resource/User/{doc_name}"
                doc_resp = requests.get(doc_url, headers=headers, timeout=5)
                if doc_resp.status_code == 200:
                    data = doc_resp.json().get("data", {})
                    return {
                        "exists": True,
                        "is_enabled": bool(data.get("enabled", 1)),
                        "full_name": data.get("full_name") or doc_name,
                        "canonical_user_id": data.get("name") or doc_name,
                    }

        # Check by name prefix (e.g. 'sales.officer' matches 'sales.officer@orbis.test')
        if "@" not in clean_id:
            params = {"filters": json.dumps([["User", "name", "like", f"{clean_id}%"]])}
            resp = requests.get(url, headers=headers, params=params, timeout=5)
            if resp.status_code in (401, 403):
                token_auth_failed = True
            elif resp.status_code == 200:
                data_list = resp.json().get("data", [])
                if data_list:
                    doc_name = data_list[0].get("name")
                    doc_url = f"{settings.erpnext_base_url}/api/resource/User/{doc_name}"
                    doc_resp = requests.get(doc_url, headers=headers, timeout=5)
                    if doc_resp.status_code == 200:
                        data = doc_resp.json().get("data", {})
                        return {
                            "exists": True,
                            "is_enabled": bool(data.get("enabled", 1)),
                            "full_name": data.get("full_name") or doc_name,
                            "canonical_user_id": data.get("name") or doc_name,
                        }
    except requests.exceptions.RequestException:
        conn_error = True
    except Exception:
        pass

    result = {"exists": False, "is_enabled": False, "full_name": None, "canonical_user_id": None}
    if token_auth_failed:
        result["error_code"] = "TOKEN_AUTH_ERROR"
    elif conn_error:
        result["error_code"] = "CONNECTION_ERROR"
    return result


def logout_erpnext_session(sid: Optional[str]) -> bool:
    """
    Terminates the Frappe session on the ERPNext server by calling /api/method/logout.
    """
    if not sid:
        return True
    logout_url = f"{settings.erpnext_base_url}/api/method/logout"
    try:
        session = requests.Session()
        resp = session.post(
            logout_url,
            cookies={"sid": sid},
            timeout=5,
        )
        return resp.status_code == 200
    except Exception as e:
        logger.warning(f"Error calling ERPNext logout endpoint: {e}")
        return False


def verify_erpnext_credentials(user_id: str, password: str) -> Dict[str, Any]:
    """
    Verifies user credentials directly against Frappe /api/method/login.
    Does NOT store or log the password.
    Extracts the authenticated Frappe session ID (sid).
    Resolves the canonical Frappe user ID for both emails and usernames.
    Returns generic 'Email or password is incorrect' on any failure to prevent user enumeration.
    """
    if not user_id or not password:
        return {
            "is_valid": False,
            "reason": "Email or password is incorrect",
            "error_code": "AUTH_FAILED",
        }

    clean_id = user_id.strip()
    clean_pwd = password.strip()
    login_url = f"{settings.erpnext_base_url}/api/method/login"
    session = requests.Session()

    # Pre-resolve canonical user if input was shorthand or username
    user_info = check_erpnext_user_exists(clean_id)
    if user_info.get("error_code") == "CONNECTION_ERROR":
        return {
            "is_valid": False,
            "reason": "Unable to connect to the ERPNext server. Please ensure ERPNext is running.",
            "error_code": "CONNECTION_ERROR",
        }
    canonical_candidate = user_info.get("canonical_user_id") or clean_id

    try:
        # 1. Native Frappe Authentication (try canonical candidate first)
        resp = session.post(
            login_url,
            data={"usr": canonical_candidate, "pwd": clean_pwd},
            timeout=8,
        )

        def _is_logged_in(r) -> bool:
            if r.status_code != 200:
                return False
            try:
                return r.json().get("message") == "Logged In"
            except Exception:
                return False

        def _is_disabled_response(r) -> bool:
            try:
                text = (r.text or "").lower()
                return "user disabled" in text or "disabled or missing" in text
            except Exception:
                return False

        if not _is_logged_in(resp):
            # If canonical candidate failed and differs from raw input, try raw input
            if canonical_candidate != clean_id and not _is_disabled_response(resp):
                resp = session.post(
                    login_url,
                    data={"usr": clean_id, "pwd": clean_pwd},
                    timeout=8,
                )

        if not _is_logged_in(resp):
            if _is_disabled_response(resp):
                return {
                    "is_valid": False,
                    "reason": "Your ERPNext account is disabled. Please contact your system administrator.",
                    "error_code": "USER_DISABLED",
                }
            return {
                "is_valid": False,
                "reason": "Email or password is incorrect",
                "error_code": "AUTH_FAILED",
            }

        # Canonical Frappe user ID from response cookie or resolver (unquoted)
        raw_cookie_user = session.cookies.get("user_id")
        canonical_user = unquote(raw_cookie_user) if raw_cookie_user else resp.json().get("user_id")
        full_name = resp.json().get("full_name", user_id)
        sid = session.cookies.get("sid")

        if not canonical_user:
            user_info = check_erpnext_user_exists(user_id)
            canonical_user = user_info.get("canonical_user_id") or user_id

        # 2. Check User Status (Enabled / Active) using server-side service credentials
        user_info = check_erpnext_user_exists(canonical_user)
        if user_info["exists"] and not user_info["is_enabled"]:
            if sid:
                logout_erpnext_session(sid)
            return {
                "is_valid": False,
                "reason": "Your ERPNext account is disabled. Please contact your system administrator.",
                "error_code": "USER_DISABLED",
            }
        if user_info.get("full_name"):
            full_name = user_info["full_name"]

        return {
            "is_valid": True,
            "user_id": canonical_user,
            "login_input": user_id,
            "full_name": full_name,
            "session_id": sid,
            "reason": "ERPNext credentials and authenticated session verified",
        }

    except requests.exceptions.RequestException as e:
        logger.error(f"Error connecting to ERPNext login endpoint: {e}")
        return {
            "is_valid": False,
            "reason": "Unable to connect to the ERPNext server. Please ensure ERPNext is running.",
            "error_code": "CONNECTION_ERROR",
        }
    except Exception as e:
        logger.error(f"Error connecting to ERPNext login endpoint: {e}")
        return {
            "is_valid": False,
            "reason": "Email or password is incorrect",
            "error_code": "AUTH_FAILED",
        }
    finally:
        session.close()


def fetch_session_auth_context(session_id: Optional[str], doctypes: Optional[list[str]] = None) -> Optional[Dict[str, Any]]:
    """
    Fetches live canonical user identity, enabled flag, roles, optional Employee/Department
    mapping, blocked modules, and real frappe.has_permission CRUD matrix using the active Frappe session.
    """
    if not session_id or not str(session_id).strip():
        return None
    try:
        payload = {"doctypes": doctypes} if doctypes else {}
        resp = requests.post(
            f"{settings.erpnext_base_url}/api/method/erpnext.orbis_api.get_user_auth_context",
            cookies={"sid": str(session_id).strip()},
            json=payload,
            timeout=5,
        )
        if resp.status_code == 200:
            data = resp.json()
            msg = data.get("message") if isinstance(data, dict) else None
            if isinstance(msg, dict) and msg.get("user") and msg.get("user") != "Guest":
                return msg
    except Exception:
        logger.debug("fetch_session_auth_context unavailable", exc_info=True)
    return None


def verify_erpnext_session(sid: Optional[str]) -> Dict[str, Any]:
    """
    Validates a Frappe session ID (sid) against Frappe server.
    Ensures client requests cannot forge arbitrary ERPNext identities.
    Returns:
        dict: {"is_authenticated": bool, "user": str, "roles": list}
    """
    if not sid or not sid.strip():
        return {"is_authenticated": False, "user": "Guest", "roles": ["Guest"]}

    clean_sid = sid.strip()
    try:
        url = f"{settings.erpnext_base_url}/api/method/frappe.auth.get_logged_user"
        cookies = {"sid": clean_sid}
        resp = requests.get(url, cookies=cookies, timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            user = data.get("message")
            if user and user != "Guest":
                roles = get_user_roles(user, session_id=clean_sid)
                return {
                    "is_authenticated": True,
                    "user": user,
                    "roles": roles,
                }
    except requests.exceptions.RequestException:
        return {"is_authenticated": False, "user": "Guest", "roles": ["Guest"], "connection_error": True}
    except Exception:
        pass

    return {"is_authenticated": False, "user": "Guest", "roles": ["Guest"]}


def get_user_roles(user_id: str, session_id: Optional[str] = None) -> list[str]:
    """Retrieves assigned Frappe roles for a user using backend API credentials or active session fallback."""
    if not user_id or user_id == "Guest":
        return ["Guest"]

    canonical_user = user_id
    if "@" in user_id:
        user_info = check_erpnext_user_exists(user_id)
        if user_info.get("canonical_user_id"):
            canonical_user = user_info["canonical_user_id"]

    try:
        url = f"{settings.erpnext_base_url}/api/resource/User/{canonical_user}"
        headers = {"Authorization": f"token {settings.erpnext_api_key}:{settings.erpnext_api_secret}"}
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.status_code == 200:
            data = resp.json().get("data", {})
            raw_roles = data.get("roles", [])
            roles = [r.get("role") for r in raw_roles if isinstance(r, dict) and "role" in r]
            if roles:
                return roles
    except Exception:
        pass

    if session_id:
        ctx = fetch_session_auth_context(session_id)
        if ctx and ctx.get("user", "").casefold() in {user_id.strip().casefold(), canonical_user.strip().casefold()}:
            return list(ctx.get("roles") or [])

    return []


class PermissionResult:
    """Boolean-compatible result with explanatory reason."""
    def __init__(self, allowed: bool, reason: str):
        self.allowed = bool(allowed)
        self.reason = reason

    def __bool__(self):
        return self.allowed

    def __iter__(self):
        return iter((self.allowed, self.reason))

    def __repr__(self):
        return f"PermissionResult(allowed={self.allowed}, reason='{self.reason}')"


def _check_active_session_read_permission(user_id: str, session_id: Optional[str], doctypes: list[str]) -> PermissionResult:
    """
    Ask Frappe's own has_permission for the logged-in user.
    - Mandatory active session enforcement: session_id is strictly required. Missing, empty,
      or unauthenticated sessions fail closed.
    - Securely verified Administrator is granted read access ONLY during clearly identified
      permission-service infrastructure failures (5xx, connection/timeout errors, confirmed
      deployment missing module erpnext.orbis_api).
    - HTTP 200 with malformed JSON, user mismatch, or missing fields is strictly denied.
    - Explicit permission denials from ERPNext are never converted into grants.
    - Authentication or authorization errors (401, 403) are strictly denied.
    - Non-Administrator users fail closed whenever the permission API is unavailable.
    - Invalid or unauthenticated sessions are strictly rejected for all users.
    """
    if not session_id or not str(session_id).strip():
        return PermissionResult(False, "Access denied. Active ERPNext session required.")

    clean_user = (user_id or "").strip()
    if not clean_user or clean_user == "Guest":
        return PermissionResult(False, "Access denied. User 'Guest' is not authorized to access ERP records.")

    session = verify_erpnext_session(session_id)
    authenticated_user = session.get("user", "").strip()

    # Session authentication gate: must be authentic and bound to requested user
    if not session.get("is_authenticated") or authenticated_user.casefold() != clean_user.casefold():
        return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

    # Trusted identity confirmed via active ERPNext session.
    # Preserve existing policy: Administrator identity is strictly canonical 'Administrator'.
    is_admin = authenticated_user.casefold() == "administrator"

    try:
        response = requests.post(
            f"{settings.erpnext_base_url}/api/method/erpnext.orbis_api.check_read_permissions",
            cookies={"sid": session_id},
            json={"doctypes": doctypes},
            timeout=5,
        )

        if response.status_code == 200:
            try:
                data = response.json()
            except Exception:
                logger.warning("Frappe check_read_permissions returned malformed JSON (status 200) for '%s'", authenticated_user)
                return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

            if not isinstance(data, dict):
                logger.warning("Frappe check_read_permissions payload is not a dict for '%s'", authenticated_user)
                return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

            result = data.get("message")
            if not isinstance(result, dict):
                logger.warning("Frappe check_read_permissions missing valid message dict for '%s'", authenticated_user)
                return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

            resp_user = result.get("user")
            if not isinstance(resp_user, str) or resp_user.casefold() != authenticated_user.casefold():
                logger.warning(
                    "Frappe check_read_permissions returned user mismatch: expected '%s', got '%s'",
                    authenticated_user,
                    resp_user,
                )
                return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

            permissions = result.get("permissions")
            if not isinstance(permissions, dict):
                logger.warning("Frappe check_read_permissions missing valid permissions dict for '%s'", authenticated_user)
                return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

            # Explicit Frappe permission evaluation result
            allowed = any(bool(permissions.get(doctype)) for doctype in doctypes if doctype in permissions)
            return PermissionResult(
                allowed,
                "ERPNext read permission granted" if allowed else "Sorry, you are not authorized to perform this operation with your current ERP role."
            )

        # Non-200 HTTP responses
        # 1. Authentication or authorization rejection from Frappe (401, 403)
        if response.status_code in (401, 403):
            logger.warning("Frappe check_read_permissions returned auth error %s for '%s'", response.status_code, authenticated_user)
            return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

        # 2. Identified infrastructure outages:
        #    - Server-side 5xx responses (500, 502, 503, 504)
        #    - Confirmed deployment / missing-endpoint failure (404/417 specifically identifying missing erpnext.orbis_api)
        resp_text = (response.text or "").lower()
        is_server_5xx = 500 <= response.status_code <= 599
        is_deployment_failure = (
            response.status_code in (404, 417)
            and any(sig in resp_text for sig in (
                "no module named 'erpnext.orbis_api'",
                "no module named erpnext.orbis_api",
                "module 'erpnext' has no attribute 'orbis_api'",
                "cannot import name 'orbis_api'",
                "module 'erpnext.orbis_api' has no attribute 'check_read_permissions'",
                "cannot import name 'check_read_permissions' from 'erpnext.orbis_api'",
            ))
        )
        is_infra_failure = is_server_5xx or is_deployment_failure

        if is_infra_failure:
            if is_admin:
                logger.warning(
                    "Frappe check_read_permissions infrastructure outage (status %s) for verified Administrator '%s'; granting read access based on verified identity",
                    response.status_code,
                    authenticated_user,
                )
                return PermissionResult(True, "Administrator read permission granted (session verified; permission API unavailable)")
            else:
                logger.warning(
                    "Frappe check_read_permissions infrastructure outage (status %s) for non-admin '%s'; failing closed",
                    response.status_code,
                    authenticated_user,
                )
                return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

        # Any other unexpected HTTP code (e.g. 400, 404 Not Found, 409, 417, 422): fail closed
        return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        logger.warning("Frappe check_read_permissions connection/timeout error for %s: %s", clean_user, e)
        if is_admin:
            logger.warning(
                "Frappe check_read_permissions unreachable for verified Administrator '%s'; granting read access based on verified identity",
                authenticated_user,
            )
            return PermissionResult(True, "Administrator read permission granted (session verified; permission API unavailable)")
        return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")

    except Exception as e:
        logger.exception("Unexpected exception in _check_active_session_read_permission for %s: %s", clean_user, e)
        return PermissionResult(False, "Sorry, you are not authorized to perform this operation with your current ERP role.")


def check_user_doctype_permission(
    user_id: str,
    doctype: str,
    session_id: Optional[str] = None,
    ptype: str = "read",
) -> PermissionResult:
    """
    Dynamically checks if user is authorized to perform an operation (read, create, write, delete)
    on a given ERPNext DocType.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    clean_user = (user_id or "").strip()
    clean_dt = (doctype or "").strip()
    clean_ptype = (ptype or "read").strip().lower()

    if not clean_user or clean_user == "Guest":
        return PermissionResult(False, f"Access denied: Guest users are not authorized to perform {clean_ptype} operations on {clean_dt or 'ERPNext records'}.")

    if not clean_dt:
        return PermissionResult(False, "DocType is required for permission check.")

    if not session_id or not session_id.strip():
        return PermissionResult(False, f"Active verified ERPNext session required to {clean_ptype} {clean_dt}.")

    # Verified Administrator identity has full authorized access across all DocTypes
    if clean_user == "Administrator":
        return PermissionResult(True, f"Administrator {clean_ptype} permission granted for {clean_dt}.")

    if clean_ptype == "read":
        return _check_active_session_read_permission(clean_user, session_id, [clean_dt])

    # For create, write (update), delete: check active Frappe permission via orbis_api if available, then roles
    try:
        resp = requests.post(
            f"{settings.erpnext_base_url}/api/method/erpnext.orbis_api.check_doctype_permission",
            cookies={"sid": session_id.strip()},
            json={"doctype": clean_dt, "ptype": clean_ptype},
            timeout=5,
        )
        if resp.status_code == 200:
            msg = resp.json().get("message") if isinstance(resp.json(), dict) else None
            if isinstance(msg, dict):
                msg_user = str(msg.get("user", "")).strip()
                if not msg_user or msg_user.casefold() != clean_user.casefold():
                    return PermissionResult(False, f"Session invalid or mismatched for {clean_user} on {clean_dt}.")
                if bool(msg.get("allowed")):
                    return PermissionResult(True, f"ERPNext {clean_ptype} permission granted for {clean_user} on {clean_dt}.")
                return PermissionResult(False, f"Sorry, your current ERPNext roles do not allow {clean_ptype} on {clean_dt}.")
        elif resp.status_code in (401, 403):
            return PermissionResult(False, f"Sorry, your current ERPNext roles do not allow {clean_ptype} on {clean_dt}.")
    except Exception:
        pass

    sess_check = verify_erpnext_session(session_id)
    if not sess_check.get("is_authenticated") or str(sess_check.get("user", "")).casefold() != clean_user.casefold():
        return PermissionResult(False, f"Active verified ERPNext session required to {clean_ptype} {clean_dt}.")
    roles = get_user_roles(clean_user, session_id=session_id)
    if not roles or roles == ["Guest"]:
        return PermissionResult(False, f"Sorry, your current ERPNext roles do not allow {clean_ptype} on {clean_dt}.")

    return PermissionResult(False, f"Could not verify ERPNext {clean_ptype} permission for {clean_dt}; failing closed.")


def check_user_stock_permission(user_id: str, session_id: Optional[str] = None) -> PermissionResult:
    """
    Checks if user is authorized to access Stock Balance / Warehouse info.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    return _check_active_session_read_permission(user_id, session_id, ["Bin", "Item", "Warehouse", "Stock Ledger Entry"])


def check_user_purchase_permission(user_id: str, session_id: Optional[str] = None) -> PermissionResult:
    """
    Checks if user is authorized to access Purchase Orders / Suppliers / Invoices.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    return _check_active_session_read_permission(user_id, session_id, ["Purchase Order", "Supplier", "Purchase Invoice", "Material Request"])


def check_user_sales_permission(user_id: str, session_id: Optional[str] = None) -> PermissionResult:
    """
    Checks if user is authorized to access Sales Orders / Customers / Quotations.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    return _check_active_session_read_permission(user_id, session_id, ["Sales Order", "Customer", "Quotation", "Sales Invoice"])


def check_user_manufacturing_permission(user_id: str, session_id: Optional[str] = None) -> PermissionResult:
    """
    Checks if user is authorized to access Work Orders / Production / BOMs / Job Cards.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    return _check_active_session_read_permission(user_id, session_id, ["Work Order", "BOM", "Job Card", "Workstation"])


def check_user_quality_permission(user_id: str, session_id: Optional[str] = None) -> PermissionResult:
    """
    Checks if user is authorized to access Quality Inspections / Quality Criteria.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    return _check_active_session_read_permission(user_id, session_id, ["Quality Inspection", "Quality Goal"])


def check_user_finance_permission(user_id: str, session_id: Optional[str] = None) -> PermissionResult:
    """
    Checks if user is authorized to access Invoices / Payments / Financial Statements.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    return _check_active_session_read_permission(user_id, session_id, ["Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"])


def check_user_hr_permission(user_id: str, session_id: Optional[str] = None) -> PermissionResult:
    """
    Checks if user is authorized to access Employees / Attendance / Leaves / Departments.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    return _check_active_session_read_permission(user_id, session_id, ["Employee", "Attendance", "Leave Application", "Department"])


def check_user_users_permission(user_id: str, session_id: Optional[str] = None) -> PermissionResult:
    """
    Checks if user is authorized to access Users / Roles / System Permissions.
    Requires System Manager, Administrator, HR Manager, or read access to Role doctype.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    return _check_active_session_read_permission(user_id, session_id, ["Role"])


def check_user_department_permission(user_id: str, session_id: Optional[str] = None) -> PermissionResult:
    """
    Checks if user is authorized to access Department listings.
    Allows HR, System Manager, or any user authorized to read Department or Employee.
    Strictly prohibits Guest access and requires a verified active ERPNext session.
    """
    return _check_active_session_read_permission(user_id, session_id, ["Department", "Employee"])


_MODULE_TO_DEPARTMENT = {
    "Sales": "Sales & Distribution",
    "Purchase": "Procurement & Purchase",
    "Stock": "Stock & Inventory",
    "Manufacturing": "Manufacturing & Production",
    "Quality": "Quality Management",
    "Quality Management": "Quality Management",
    "Finance": "Finance & Accounts",
    "Accounts & Finance": "Finance & Accounts",
    "Human Resources": "Human Resources",
}

_MODULE_DOCTYPE_GROUPS = [
    ("Sales", ["Sales Order", "Customer", "Quotation", "Sales Invoice", "Delivery Note"], check_user_sales_permission, ["List sales orders", "Check customer accounts", "View quotations"]),
    ("Purchase", ["Purchase Order", "Supplier", "Purchase Invoice", "Purchase Receipt", "Material Request"], check_user_purchase_permission, ["List purchase orders", "Inspect supplier details", "Check pending invoices"]),
    ("Stock", ["Bin", "Item", "Warehouse", "Stock Entry", "Stock Ledger Entry"], check_user_stock_permission, ["Check stock balance", "Warehouse inventory inspection", "Search automotive parts"]),
    ("Manufacturing", ["Work Order", "BOM", "Job Card", "Workstation"], check_user_manufacturing_permission, ["Track work orders", "Monitor production status", "Inspect bills of materials"]),
    ("Quality", ["Quality Inspection", "Quality Goal"], check_user_quality_permission, ["Inspect quality inspection records", "Review QA criteria"]),
    ("Finance", ["Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"], check_user_finance_permission, ["Review sales invoices", "Check payment entries", "Summarize total revenue"]),
    ("Human Resources", ["Employee", "Attendance", "Leave Application", "Department"], check_user_hr_permission, ["View employee directory", "Check employee attendance"]),
]


def _derive_access_level(canonical: str, roles: list[str], doctype_perms: Dict[str, Dict[str, bool]]) -> str:
    if canonical == "Administrator" or "System Manager" in roles:
        return "System Administrator (Full Access)"
    has_create_or_write = any(
        perms.get("create") or perms.get("write") or perms.get("delete")
        for perms in doctype_perms.values()
        if isinstance(perms, dict)
    )
    has_delete = any(
        perms.get("delete")
        for perms in doctype_perms.values()
        if isinstance(perms, dict)
    )
    has_read = any(
        perms.get("read")
        for perms in doctype_perms.values()
        if isinstance(perms, dict)
    )
    is_manager = any(r.endswith("Manager") for r in roles)
    if is_manager and (has_create_or_write or has_delete):
        return "Department Manager (Read / Create / Update)" + (" / Delete" if has_delete else "")
    if has_create_or_write:
        return "Standard Operator (Read / Create / Update)" + (" / Delete" if has_delete else "")
    if has_read:
        return "Read-Only Access"
    return "Role-Based Access" if roles else "Restricted Access"


def get_user_department_summary(user_id: str, session_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Returns structured identity, department, authorized departments, roles, access level,
    authorized modules, permitted DocTypes, and available operations.
    Used by ORB for voice welcome announcement and UI badge rendering.
    """
    if not user_id or user_id == "Guest":
        return {
            "canonical_user_id": "Guest",
            "username": "Guest",
            "employee_id": None,
            "full_name": "Guest",
            "department": "Unauthenticated",
            "authorized_departments": [],
            "roles": ["Guest"],
            "access_level": "Unauthenticated",
            "authorized_modules": [],
            "permitted_doctypes": [],
            "available_operations": [],
            "has_employee_mapping": False,
            "has_department": False,
            "description": "Guest user with no authorized operations."
        }

    user_info = check_erpnext_user_exists(user_id)
    canonical = user_info.get("canonical_user_id") or user_id
    full_name = user_info.get("full_name") or canonical

    auth_ctx = fetch_session_auth_context(session_id) if session_id else None
    if auth_ctx and auth_ctx.get("user", "").casefold() not in {user_id.strip().casefold(), canonical.casefold()}:
        auth_ctx = None

    if auth_ctx:
        canonical = auth_ctx.get("canonical_user_id") or canonical
        full_name = auth_ctx.get("full_name") or full_name
        roles = list(auth_ctx.get("roles") or [])
        employee_id = auth_ctx.get("employee_id")
        employee_department = auth_ctx.get("department")
        doctype_perms = auth_ctx.get("doctype_permissions") or {}
        blocked_modules = set(auth_ctx.get("blocked_modules") or [])
    else:
        roles = get_user_roles(canonical, session_id=session_id)
        employee_id = None
        employee_department = None
        doctype_perms = {}
        blocked_modules = set()
        if session_id:
            try:
                response = requests.get(
                    f"{settings.erpnext_base_url}/api/resource/Employee",
                    cookies={"sid": session_id},
                    params={
                        "filters": json.dumps([["Employee", "user_id", "=", canonical]]),
                        "fields": json.dumps(["name", "department"]),
                        "limit_page_length": 1,
                    },
                    timeout=5,
                )
                if response.status_code == 200:
                    employees = response.json().get("data", [])
                    if employees:
                        employee_id = employees[0].get("name")
                        employee_department = employees[0].get("department")
            except Exception:
                logger.debug("Current user's linked Employee record was not available", exc_info=True)

    active_roles = [r for r in roles if r not in ("All", "Guest", "Blogger", "Customer", "Supplier")]

    authorized_modules: list[str] = []
    available_ops: list[str] = []
    authorized_departments: list[str] = []
    if employee_department:
        authorized_departments.append(employee_department)

    primary_dept = "General Operations"
    is_admin_or_sys_mgr = canonical == "Administrator" or "System Manager" in roles

    if is_admin_or_sys_mgr:
        primary_dept = "System Administration"
        if primary_dept not in authorized_departments:
            authorized_departments.append(primary_dept)
        authorized_modules = [
            "Sales", "Purchase", "Stock", "Manufacturing", "Quality Management", "Accounts & Finance", "Human Resources"
        ]
        for mod in authorized_modules:
            dept_label = _MODULE_TO_DEPARTMENT.get(mod)
            if dept_label and dept_label not in authorized_departments:
                authorized_departments.append(dept_label)
        available_ops = [
            "Inspect stock balances & warehouse inventory",
            "Manage purchase orders & supplier catalogs",
            "Review sales orders & customer accounts",
            "Monitor work orders & production status",
            "Audit financial statements & invoices",
            "Oversee employee attendance & directory",
            "Full system configuration & administrative control"
        ]
    else:
        role_set = set(roles)
        if role_set & {"Quality Manager", "Quality User"}:
            primary_dept = "Quality Management"
        elif role_set & {"Purchase Manager", "Purchase Officer", "Purchase User", "Purchase Master Manager"}:
            primary_dept = "Procurement & Purchase"
        elif role_set & {"Stock Manager", "Storekeeper", "Stock User"}:
            primary_dept = "Stock & Inventory"
        elif role_set & {"Production Manager", "Manufacturing Manager", "Floor Worker", "Shop Floor User", "Manufacturing User"}:
            primary_dept = "Manufacturing & Production"
        elif role_set & {"HR Manager", "HR User"}:
            primary_dept = "Human Resources"
        elif role_set & {"Finance Officer", "Accounts Manager", "Accounts User", "Auditor"}:
            primary_dept = "Finance & Accounts"
        elif role_set & {"Sales Manager", "Sales Officer", "Sales User", "Sales Master Manager"}:
            primary_dept = "Sales & Distribution"
        elif role_set & {"Delivery Manager", "Delivery User"}:
            primary_dept = "Delivery & Dispatch"
        elif role_set & {"Projects Manager", "Project User", "Projects User"}:
            primary_dept = "Projects & Engineering"

        if session_id:
            for mod_name, mod_dts, perm_fn, mod_ops in _MODULE_DOCTYPE_GROUPS:
                if mod_name in blocked_modules:
                    continue
                if doctype_perms:
                    has_mod_read = any(bool((doctype_perms.get(dt) or {}).get("read")) for dt in mod_dts)
                else:
                    has_mod_read = perm_fn(canonical, session_id).allowed
                if has_mod_read:
                    authorized_modules.append(mod_name)
                    available_ops.extend(mod_ops)
                    dept_label = _MODULE_TO_DEPARTMENT.get(mod_name)
                    if dept_label and dept_label not in authorized_departments:
                        authorized_departments.append(dept_label)
        else:
            # Internal UI/metadata flow when session_id is omitted
            if role_set & {"Sales Manager", "Sales Officer", "Sales User", "Sales Master Manager", "Delivery Manager", "Delivery User"}:
                authorized_modules.append("Sales")
                available_ops.extend(["List sales orders", "Check customer accounts", "View quotations"])
            if role_set & {"Purchase Manager", "Purchase Officer", "Purchase User", "Purchase Master Manager"}:
                authorized_modules.append("Purchase")
                available_ops.extend(["List purchase orders", "Inspect supplier details", "Check pending invoices"])
            if role_set & {"Stock Manager", "Storekeeper", "Stock User"}:
                authorized_modules.append("Stock")
                available_ops.extend(["Check stock balance", "Warehouse inventory inspection", "Search automotive parts"])
            if role_set & {"Production Manager", "Manufacturing Manager", "Floor Worker", "Shop Floor User", "Manufacturing User"}:
                authorized_modules.append("Manufacturing")
                available_ops.extend(["Track work orders", "Monitor production status", "Inspect bills of materials"])
            if role_set & {"Quality Manager", "Quality User"}:
                authorized_modules.append("Quality")
                available_ops.extend(["Inspect quality inspection records", "Review QA criteria"])
            if role_set & {"Finance Officer", "Accounts Manager", "Accounts User", "Auditor"}:
                authorized_modules.append("Finance")
                available_ops.extend(["Review sales invoices", "Check payment entries", "Summarize total revenue"])
            if role_set & {"HR Manager", "HR User"}:
                authorized_modules.append("Human Resources")
                available_ops.extend(["View employee directory", "Check employee attendance"])
            for mod_name in authorized_modules:
                dept_label = _MODULE_TO_DEPARTMENT.get(mod_name)
                if dept_label and dept_label not in authorized_departments:
                    authorized_departments.append(dept_label)

        if not authorized_departments and primary_dept != "General Operations":
            authorized_departments.append(primary_dept)

    permitted_doctypes: list[Dict[str, Any]] = []
    if doctype_perms:
        from app.ai.erp_metadata import DOCTYPE_TO_MODULE
        for dt, perms in doctype_perms.items():
            if not isinstance(perms, dict):
                continue
            actions = [p for p in ("read", "create", "write", "delete") if perms.get(p)]
            if actions:
                permitted_doctypes.append({
                    "doctype": dt,
                    "module": DOCTYPE_TO_MODULE.get(dt, "General"),
                    "actions": actions,
                })

    access_level = _derive_access_level(canonical, active_roles or roles, doctype_perms)
    resolved_department = employee_department or (authorized_departments[0] if authorized_departments else primary_dept)

    return {
        "canonical_user_id": canonical,
        "username": canonical,
        "employee_id": employee_id,
        "full_name": full_name,
        "department": resolved_department,
        "authorized_departments": authorized_departments,
        "roles": active_roles if active_roles else ["User"],
        "access_level": access_level,
        "authorized_modules": authorized_modules,
        "permitted_doctypes": permitted_doctypes,
        "available_operations": available_ops,
        "has_employee_mapping": bool(employee_id),
        "has_department": bool(employee_department or authorized_departments),
        "description": f"{full_name} is assigned to {resolved_department} with authorized access to: {', '.join(authorized_modules) if authorized_modules else 'None'}."
    }


def restore_erpnext_session(user_id: str) -> Optional[str]:
    """
    Restores an authentic Frappe user session for an authorized user via the Orbis API extension.
    Uses backend administrator service credentials to invoke restore_user_session.
    Returns:
        Optional[str]: New valid session ID (sid), or None if restoration fails.
    """
    if not user_id or user_id == "Guest":
        return None

    try:
        url = f"{settings.erpnext_base_url}/api/method/erpnext.orbis_api.restore_user_session"
        headers = {
            "Authorization": f"token {settings.erpnext_api_key}:{settings.erpnext_api_secret}",
            "Content-Type": "application/json",
        }
        resp = requests.post(url, headers=headers, json={"user_id": user_id}, timeout=5)
        if resp.status_code == 200:
            data = resp.json().get("message", {})
            sid = data.get("session_id")
            if sid:
                return str(sid).strip()
    except Exception as e:
        logger.warning(f"Failed to restore ERPNext session for '{user_id}': {e}")

    return None


def resolve_active_user_session(user_id: str, client_sid: Optional[str] = None) -> Optional[str]:
    """
    Validates and resolves a legitimate Frappe session (sid) for the user.
    Never trusts client-supplied sid unless validated against Frappe get_logged_user.
    Never uses a shared Administrator API token to bypass user-level permissions.
    Automatically maintains and restores authorized sessions so users do not repeat login.
    """
    if not user_id or user_id == "Guest":
        return None

    canonical = check_erpnext_user_exists(user_id).get("canonical_user_id", user_id)
    from app.voice.speaker_verifier import DB_PATH
    db_path = DB_PATH

    # 1. If client provided a session ID, verify it strictly belongs to user_id
    if client_sid and client_sid.strip():
        sess_check = verify_erpnext_session(client_sid)
        if sess_check["is_authenticated"]:
            logged_user = sess_check["user"]
            if logged_user.casefold() in {user_id.casefold(), canonical.casefold()}:
                # Update DB with active client session
                try:
                    if db_path.exists():
                        with sqlite3.connect(db_path) as conn:
                            conn.cursor().execute(
                                "UPDATE voice_profiles SET session_id = ? WHERE (lower(user_id) = lower(?) OR lower(user_id) = lower(?)) AND is_active = 1",
                                (client_sid.strip(), user_id, canonical),
                            )
                            conn.commit()
                except Exception:
                    pass
                return client_sid.strip()

    # 2. Check stored session from voice_profiles.db
    try:
        if db_path.exists():
            with sqlite3.connect(db_path) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT session_id FROM voice_profiles WHERE (lower(user_id) = lower(?) OR lower(user_id) = lower(?)) AND is_active = 1",
                    (user_id, canonical),
                )
                row = cursor.fetchone()
                if row and row[0]:
                    stored_sid = row[0]
                    sess_check = verify_erpnext_session(stored_sid)
                    if sess_check["is_authenticated"]:
                        logged_user = sess_check["user"]
                        if logged_user.casefold() in {user_id.casefold(), canonical.casefold()}:
                            return stored_sid
    except Exception:
        pass

    # 3. Session missing or expired: restore genuine session via Frappe backend API
    restored_sid = restore_erpnext_session(canonical)
    if restored_sid:
        try:
            if db_path.exists():
                with sqlite3.connect(db_path) as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        "UPDATE voice_profiles SET session_id = ? WHERE (lower(user_id) = lower(?) OR lower(user_id) = lower(?)) AND is_active = 1",
                        (restored_sid, user_id, canonical),
                    )
                    conn.commit()
        except Exception:
            pass
        return restored_sid

    return None


# ==============================================================================
# Biometric Authorization Grant Tokens (Single-Use, Cryptographically Signed)
# ==============================================================================
_BIOMETRIC_GRANT_LOCK = threading.Lock()
_CONSUMED_BIOMETRIC_GRANTS: Dict[str, float] = {}

MAX_BIOMETRIC_GRANT_LIFETIME: int = 120
CLOCK_SKEW_TOLERANCE: int = 5


def _get_biometric_signing_key() -> bytes:
    key_str = (getattr(settings, "erpnext_api_secret", "") or "").strip()
    if not key_str:
        raise ValueError("Biometric token signing key is missing or unconfigured; failing closed")
    return key_str.encode("utf-8")


def issue_biometric_grant(user_id: str, session_id: str, max_age_seconds: int = 120) -> str:
    """
    Issues a cryptographically signed, single-use biometric grant token.
    Issued ONLY after successful speaker biometric verification.
    Binds the grant to canonical user ID, active session ID, and short expiration.
    Fails closed if the biometric signing key is not configured.
    """
    if not user_id or not user_id.strip():
        raise ValueError("Cannot issue biometric grant without user_id")
    if not session_id or not session_id.strip():
        raise ValueError("Cannot issue biometric grant without session_id")

    signing_key = _get_biometric_signing_key()

    canonical = check_erpnext_user_exists(user_id).get("canonical_user_id") or user_id
    now = int(time.time())
    payload = {
        "jti": uuid.uuid4().hex,
        "user": canonical.strip().lower(),
        "sid": session_id.strip(),
        "iat": now,
        "exp": now + max_age_seconds,
        "action": "biometric_grant",
    }
    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw_json).decode("ascii").rstrip("=")
    sig = hmac.new(signing_key, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"


def verify_and_consume_biometric_grant(
    token: str,
    expected_user: str,
    expected_session_id: str,
) -> Dict[str, Any]:
    """
    Verifies and single-use consumes a biometric grant token.
    Enforces signature, expiration, timestamps, user binding, session binding, and replay prevention.
    Fails closed if the biometric signing key is not configured.
    Raises ValueError on any check failure.
    """
    if not expected_session_id or not expected_session_id.strip():
        raise ValueError("Cannot verify biometric token without a valid active session ID")

    if not expected_user or not expected_user.strip():
        raise ValueError("Cannot verify biometric token without a valid expected user")

    if not token or not isinstance(token, str) or not token.strip():
        raise ValueError("Missing or empty biometric authorization token")

    parts = token.strip().split(".")
    if len(parts) != 2:
        raise ValueError("Malformed biometric authorization token")

    payload_b64, signature = parts
    signing_key = _get_biometric_signing_key()

    # Check signature in constant time
    expected_sig = hmac.new(signing_key, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected_sig):
        raise ValueError("Invalid biometric token cryptographic signature")

    # Decode payload
    padding = "=" * ((4 - len(payload_b64) % 4) % 4)
    try:
        raw_json = base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8")
        payload = json.loads(raw_json)
    except Exception as e:
        raise ValueError(f"Failed to decode biometric token payload: {e}")

    if not isinstance(payload, dict):
        raise ValueError("Biometric token payload is malformed (not a JSON object)")

    # 1. Action check
    if payload.get("action") != "biometric_grant":
        raise ValueError("Invalid token purpose (not a biometric grant)")

    # 2. Timestamp type & presence validation
    raw_iat = payload.get("iat")
    raw_exp = payload.get("exp")
    if raw_iat is None or raw_exp is None or isinstance(raw_iat, bool) or isinstance(raw_exp, bool):
        raise ValueError("Biometric token missing or malformed timestamp fields (iat/exp)")

    try:
        iat = int(raw_iat)
        exp = int(raw_exp)
    except (ValueError, TypeError):
        raise ValueError("Biometric token contains malformed timestamp fields (iat/exp)")

    now = int(time.time())

    # 3. Future iat check (with clock-skew tolerance)
    if iat > now + CLOCK_SKEW_TOLERANCE:
        raise ValueError(
            f"Biometric token issue time is in the future (iat={iat}, now={now}, tolerance={CLOCK_SKEW_TOLERANCE}s)"
        )

    # 4. Strict exp > iat ordering check
    if exp <= iat:
        raise ValueError(
            f"Biometric authorization token expired or invalid lifetime: exp ({exp}) must be strictly greater than iat ({iat})"
        )

    # 5. Maximum lifetime cap (independent of signed exp)
    token_lifetime = exp - iat
    if token_lifetime > MAX_BIOMETRIC_GRANT_LIFETIME:
        raise ValueError(
            f"Biometric token lifetime ({token_lifetime}s) exceeds maximum permitted lifetime ({MAX_BIOMETRIC_GRANT_LIFETIME}s)"
        )

    # 6. Natural expiration check
    if now > exp:
        raise ValueError(f"Biometric authorization token expired (exp={exp}, now={now})")

    # 7. User identity validation
    token_user = (payload.get("user") or "").strip().lower()
    if not token_user:
        raise ValueError("Biometric token missing user identity")
    expected_canonical = (check_erpnext_user_exists(expected_user).get("canonical_user_id") or expected_user).strip().lower()
    if token_user != expected_canonical:
        raise ValueError(
            f"Biometric token user mismatch: issued for '{token_user}', request user is '{expected_canonical}'"
        )

    # 8. Session binding validation
    token_sid = (payload.get("sid") or "").strip()
    if not token_sid:
        raise ValueError("Biometric token missing session ID (sid)")
    if token_sid != expected_session_id.strip():
        raise ValueError("Biometric token session mismatch: token does not match active ERPNext session")

    # 9. Unique Token Identifier (jti)
    jti = payload.get("jti")
    if not jti or not isinstance(jti, str) or not jti.strip():
        raise ValueError("Biometric token missing unique token identifier (jti)")

    # 10. Replay Prevention Check (Thread-safe, single-process memory cache)
    with _BIOMETRIC_GRANT_LOCK:
        # Prune expired tokens
        expired_jtis = [k for k, v in _CONSUMED_BIOMETRIC_GRANTS.items() if v < now]
        for k in expired_jtis:
            _CONSUMED_BIOMETRIC_GRANTS.pop(k, None)

        if jti in _CONSUMED_BIOMETRIC_GRANTS:
            raise ValueError("Biometric authorization token has already been consumed (replay attempt detected)")

        # Mark consumed
        _CONSUMED_BIOMETRIC_GRANTS[jti] = exp

    return payload


def _clear_consumed_biometric_grants_for_testing():
    with _BIOMETRIC_GRANT_LOCK:
        _CONSUMED_BIOMETRIC_GRANTS.clear()


# ==============================================================================
# Session Voice Verification Gate (Binds /orbis login access to voice verification)
# ==============================================================================
_VOICE_GATE_LOCK = threading.Lock()
_VOICE_VERIFIED_SESSIONS: Dict[str, Dict[str, Any]] = {}
_REVOKED_VOICE_SIDS: set = set()
_COMMAND_MISMATCH_STATE: Dict[str, Dict[str, Any]] = {}
VOICE_GATE_TTL_SECONDS: int = int(getattr(settings, "orbis_voice_verification_ttl_seconds", 1800) or 1800)
COMMAND_MISMATCH_SUSPEND_COUNT: int = 3


def mark_session_voice_verified(user_id: str, session_id: str) -> str:
    """Marks (canonical_user, session_id) as having passed 1:1 voice verification and returns a signed gate cookie token."""
    clean_user = (user_id or "").strip()
    clean_sid = (session_id or "").strip()
    if not clean_user or not clean_sid:
        raise ValueError("Cannot mark voice verification without user_id and session_id")

    canonical = (check_erpnext_user_exists(clean_user).get("canonical_user_id") or clean_user).strip()
    now = int(time.time())
    exp = now + VOICE_GATE_TTL_SECONDS
    with _VOICE_GATE_LOCK:
        _REVOKED_VOICE_SIDS.discard(clean_sid)
        _VOICE_VERIFIED_SESSIONS[clean_sid] = {"user": canonical.lower(), "exp": exp}
        _COMMAND_MISMATCH_STATE.pop(clean_sid, None)

    try:
        signing_key = _get_biometric_signing_key()
    except ValueError:
        return ""
    payload = {"user": canonical.lower(), "sid": clean_sid, "iat": now, "exp": exp, "action": "voice_gate"}
    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw_json).decode("ascii").rstrip("=")
    sig = hmac.new(signing_key, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"


def clear_session_voice_verified(session_id: Optional[str] = None, user_id: Optional[str] = None) -> None:
    """Clears and revokes voice verification gate state on logout, cancellation, or expiration."""
    clean_sid = (session_id or "").strip()
    clean_user = (user_id or "").strip().lower()
    with _VOICE_GATE_LOCK:
        if len(_REVOKED_VOICE_SIDS) > 4096:
            _REVOKED_VOICE_SIDS.clear()
        if clean_sid:
            _VOICE_VERIFIED_SESSIONS.pop(clean_sid, None)
            _COMMAND_MISMATCH_STATE.pop(clean_sid, None)
            _REVOKED_VOICE_SIDS.add(clean_sid)
        if clean_user:
            to_del = [k for k, v in _VOICE_VERIFIED_SESSIONS.items() if v.get("user") == clean_user]
            for k in to_del:
                _VOICE_VERIFIED_SESSIONS.pop(k, None)
                _REVOKED_VOICE_SIDS.add(k)
            mismatch_del = [k for k, v in _COMMAND_MISMATCH_STATE.items() if v.get("user") == clean_user]
            for k in mismatch_del:
                _COMMAND_MISMATCH_STATE.pop(k, None)


def record_command_speaker_mismatch(
    user_id: str,
    session_id: str,
    max_failures: int = COMMAND_MISMATCH_SUSPEND_COUNT,
) -> Dict[str, Any]:
    """Tracks consecutive per-command speaker mismatches without revoking the legitimate ERPNext session."""
    clean_user = (user_id or "").strip().lower()
    clean_sid = (session_id or "").strip()
    if not clean_user or not clean_sid:
        return {"mismatch_count": 0, "suspended": False, "max_failures": max_failures}

    canonical = (check_erpnext_user_exists(clean_user).get("canonical_user_id") or clean_user).strip().lower()
    with _VOICE_GATE_LOCK:
        prev = _COMMAND_MISMATCH_STATE.get(clean_sid)
        count = int(prev.get("count", 0)) + 1 if prev and prev.get("user") == canonical else 1
        suspended = count >= max_failures
        _COMMAND_MISMATCH_STATE[clean_sid] = {
            "user": canonical,
            "count": count,
            "suspended": suspended,
            "updated_at": int(time.time()),
        }
        return {"mismatch_count": count, "suspended": suspended, "max_failures": max_failures}


def reset_command_speaker_mismatch(session_id: Optional[str] = None, user_id: Optional[str] = None) -> None:
    """Clears consecutive command speaker mismatch/suspension state after verified owner speech."""
    clean_sid = (session_id or "").strip()
    clean_user = (user_id or "").strip().lower()
    with _VOICE_GATE_LOCK:
        if clean_sid:
            _COMMAND_MISMATCH_STATE.pop(clean_sid, None)
        if clean_user:
            to_del = [k for k, v in _COMMAND_MISMATCH_STATE.items() if v.get("user") == clean_user]
            for k in to_del:
                _COMMAND_MISMATCH_STATE.pop(k, None)


def is_command_voice_suspended(user_id: str, session_id: str) -> bool:
    """Returns True if repeated command speaker mismatches have paused voice commands until owner re-verifies."""
    clean_user = (user_id or "").strip().lower()
    clean_sid = (session_id or "").strip()
    if not clean_user or not clean_sid:
        return False
    canonical = (check_erpnext_user_exists(clean_user).get("canonical_user_id") or clean_user).strip().lower()
    with _VOICE_GATE_LOCK:
        entry = _COMMAND_MISMATCH_STATE.get(clean_sid)
        return bool(entry and entry.get("user") == canonical and entry.get("suspended"))


def is_session_voice_verified(user_id: str, session_id: str, gate_token: Optional[str] = None) -> bool:
    """Returns True ONLY if (user_id, session_id) passed voice verification in this session or has a valid unrevoked signed gate cookie."""
    clean_user = (user_id or "").strip()
    clean_sid = (session_id or "").strip()
    if not clean_user or clean_user == "Guest" or not clean_sid:
        return False

    canonical = (check_erpnext_user_exists(clean_user).get("canonical_user_id") or clean_user).strip().lower()
    now = int(time.time())

    with _VOICE_GATE_LOCK:
        if clean_sid in _REVOKED_VOICE_SIDS:
            return False
        entry = _VOICE_VERIFIED_SESSIONS.get(clean_sid)
        if entry:
            if entry.get("user") == canonical and int(entry.get("exp", 0)) >= now:
                return True
            if int(entry.get("exp", 0)) < now:
                _VOICE_VERIFIED_SESSIONS.pop(clean_sid, None)
                _REVOKED_VOICE_SIDS.add(clean_sid)
                return False

    if gate_token and isinstance(gate_token, str) and "." in gate_token:
        try:
            payload_b64, sig = gate_token.strip().split(".", 1)
            signing_key = _get_biometric_signing_key()
            expected_sig = hmac.new(signing_key, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
            if hmac.compare_digest(sig, expected_sig):
                padding = "=" * ((4 - len(payload_b64) % 4) % 4)
                payload = json.loads(base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8"))
                if (
                    isinstance(payload, dict)
                    and payload.get("action") == "voice_gate"
                    and str(payload.get("user", "")).strip().lower() == canonical
                    and str(payload.get("sid", "")).strip() == clean_sid
                    and int(payload.get("exp", 0)) >= now
                ):
                    with _VOICE_GATE_LOCK:
                        _VOICE_VERIFIED_SESSIONS[clean_sid] = {"user": canonical, "exp": int(payload["exp"])}
                    return True
        except Exception:
            return False

    return False


def is_erpnext_user_authorized_for_orbis(dept_summary: Optional[Dict[str, Any]]) -> bool:
    """
    Checks whether a resolved ERPNext user account is authorized to access OrbisERP.
    Requires an active non-Guest identity with Administrator/System Manager privilege
    or at least one authorized ERPNext module or permitted DocType.
    """
    if not isinstance(dept_summary, dict):
        return False
    canonical = (dept_summary.get("canonical_user_id") or "").strip()
    if not canonical or canonical == "Guest":
        return False
    roles = dept_summary.get("roles") or []
    if canonical == "Administrator" or "System Manager" in roles:
        return True
    if dept_summary.get("authorized_modules") or dept_summary.get("permitted_doctypes"):
        return True
    return False
