from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pathlib import Path

from .auth import create_session_token, is_authenticated, verify_admin_password
from .config import SESSION_COOKIE
from .services import docker_ops, dns as dns_service, firewall_bans, logs, mail, rate_limits, send_aliases, smtp_allow
from .urls import webmail_url

app = FastAPI(title="Mail Admin Panel", docs_url=None, redoc_url=None)

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


def _log_line_class(line: str) -> str:
    lower = line.lower()
    if "**" in line or "error" in lower or "failed" in lower or "deferred" in lower or "rejected" in lower:
        return "log-error"
    if "=>" in line or "completed" in lower or "250 2.0.0 ok" in lower:
        return "log-ok"
    if "<=" in line:
        return "log-in"
    if "tls error" in lower or "panic" in lower:
        return "log-warn"
    return ""


templates.env.filters["log_class"] = _log_line_class


def render(request: Request, template: str, status_code: int = 200, **context):
    context.setdefault("webmail_url", webmail_url(request))
    context["request"] = request
    return templates.TemplateResponse(template, context, status_code=status_code)


def require_auth(request: Request):
    if not is_authenticated(request):
        return RedirectResponse("/login", status_code=303)
    return None


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if is_authenticated(request):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", error=None)


@app.post("/login")
async def login_submit(request: Request, password: str = Form(...)):
    if verify_admin_password(password):
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(SESSION_COOKIE, create_session_token(), httponly=True, samesite="lax")
        return response
    return render(request, "login.html", status_code=401, error="Invalid password")


@app.get("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    if redirect := require_auth(request):
        return redirect
    info = mail.get_server_info()
    services = docker_ops.all_service_status()
    return render(
        request,
        "dashboard.html",
        info=info,
        services=services,
        message=request.query_params.get("msg"),
    )


@app.get("/domains", response_class=HTMLResponse)
async def domains_page(request: Request):
    if redirect := require_auth(request):
        return redirect
    domains = mail.list_domains()
    selector = mail.read_text_file(mail.DKIM_SELECTOR_FILE, "")
    hostname = mail.read_text_file(mail.PRIMARY_HOSTNAME_FILE, "")
    smtp_allow.ensure_defaults()
    domain_dns = {}
    for domain in domains:
        dkim_raw = docker_ops.read_dkim_record(domain, selector) if selector else None
        domain_dns[domain] = dns_service.domain_dns_records(
            domain, hostname, selector, dkim_raw
        )
    return render(
        request,
        "domains.html",
        domains=domains,
        domain_dns=domain_dns,
        smtp_allow_ips=smtp_allow.list_allow_ips(),
        smtp_allow_mode=smtp_allow.get_mode(),
        smtp_gmail_domains=smtp_allow.get_gmail_domains(),
        selector=selector,
        hostname=hostname,
        message=request.query_params.get("msg"),
        error=request.query_params.get("error"),
    )


@app.post("/domains/add")
async def domains_add(request: Request, domain: str = Form(...)):
    if redirect := require_auth(request):
        return redirect
    try:
        mail.add_domain(domain)
        docker_ops.run_setup_dkim()
        docker_ops.restart_mail_services()
        return RedirectResponse(f"/domains?msg=Domain+{domain}+added", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/domains?error={quote(str(exc))}", status_code=303)


@app.post("/domains/delete")
async def domains_delete(request: Request, domain: str = Form(...)):
    if redirect := require_auth(request):
        return redirect
    try:
        mail.remove_domain(domain)
        smtp_allow.remove_domain(domain)
        docker_ops.restart_mail_services()
        return RedirectResponse(f"/domains?msg=Domain+{domain}+removed", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/domains?error={quote(str(exc))}", status_code=303)


@app.post("/domains/smtp-allow/mode")
async def domains_smtp_allow_mode(request: Request, mode: str = Form(...)):
    if redirect := require_auth(request):
        return redirect
    try:
        smtp_allow.set_mode(mode)
        docker_ops.apply_smtp_allow()
        label = "Any+IP" if mode == "any" else "Allowlisted+IPs+only"
        return RedirectResponse(f"/domains?msg=SMTP+policy+updated:+{label}", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/domains?error={quote(str(exc))}", status_code=303)


@app.post("/domains/smtp-allow/gmail")
async def domains_smtp_allow_gmail(
    request: Request,
    domain: str = Form(...),
    gmail: str = Form(""),
):
    if redirect := require_auth(request):
        return redirect
    enabled = gmail == "on"
    try:
        smtp_allow.set_gmail(domain, enabled)
        docker_ops.apply_smtp_allow()
        state = "enabled" if enabled else "disabled"
        return RedirectResponse(
            f"/domains?msg=Gmail+send+access+{state}+for+{quote(domain)}&domain={quote(domain)}",
            status_code=303,
        )
    except Exception as exc:
        return RedirectResponse(f"/domains?error={quote(str(exc))}", status_code=303)


@app.post("/domains/smtp-allow/add")
async def domains_smtp_allow_add(
    request: Request,
    domain: str = Form(...),
    ip: str = Form(...),
):
    if redirect := require_auth(request):
        return redirect
    try:
        smtp_allow.add_ip(domain, ip)
        docker_ops.apply_smtp_allow()
        return RedirectResponse(
            f"/domains?msg=Allowed+SMTP+IP+{quote(ip)}+for+{quote(domain)}&domain={quote(domain)}",
            status_code=303,
        )
    except Exception as exc:
        return RedirectResponse(f"/domains?error={quote(str(exc))}", status_code=303)


@app.post("/domains/smtp-allow/delete")
async def domains_smtp_allow_delete(
    request: Request,
    domain: str = Form(...),
    ip: str = Form(...),
):
    if redirect := require_auth(request):
        return redirect
    try:
        smtp_allow.remove_ip(domain, ip)
        docker_ops.apply_smtp_allow()
        return RedirectResponse(
            f"/domains?msg=Removed+SMTP+IP+{quote(ip)}+for+{quote(domain)}&domain={quote(domain)}",
            status_code=303,
        )
    except Exception as exc:
        return RedirectResponse(f"/domains?error={quote(str(exc))}", status_code=303)


@app.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    if redirect := require_auth(request):
        return redirect
    rate_limits.ensure_defaults()
    return render(
        request,
        "users.html",
        users=rate_limits.users_with_tiers(),
        tiers=rate_limits.list_tiers(),
        domains=mail.list_domains(),
        message=request.query_params.get("msg"),
        error=request.query_params.get("error"),
    )


@app.post("/users/add")
async def users_add(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    tier_id: str = Form("level2"),
):
    if redirect := require_auth(request):
        return redirect
    if password != confirm_password:
        return RedirectResponse("/users?error=Passwords+do+not+match", status_code=303)
    try:
        mail.upsert_user(email, password)
        rate_limits.set_user_tier(email, tier_id)
        docker_ops.restart_mail_services()
        return RedirectResponse(f"/users?msg=User+{email}+saved", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/users?error={quote(str(exc))}", status_code=303)


@app.post("/users/password")
async def users_password(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    if redirect := require_auth(request):
        return redirect
    if password != confirm_password:
        return RedirectResponse("/users?error=Passwords+do+not+match", status_code=303)
    try:
        mail.upsert_user(email, password)
        docker_ops.restart_mail_services()
        return RedirectResponse(f"/users?msg=Password+updated+for+{email}", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/users?error={quote(str(exc))}", status_code=303)


@app.post("/users/delete")
async def users_delete(request: Request, email: str = Form(...)):
    if redirect := require_auth(request):
        return redirect
    try:
        mail.delete_user(email)
        rate_limits.remove_user_assignment(email)
        send_aliases.remove_for_user(email)
        rate_limits.sync_lookup_files()
        docker_ops.restart_mail_services()
        return RedirectResponse(f"/users?msg=User+{email}+deleted", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/users?error={quote(str(exc))}", status_code=303)


@app.post("/users/tier")
async def users_tier(
    request: Request,
    email: str = Form(...),
    tier_id: str = Form(...),
):
    if redirect := require_auth(request):
        return redirect
    try:
        rate_limits.set_user_tier(email, tier_id)
        docker_ops.apply_rate_limits()
        return RedirectResponse(f"/users?msg=Rate+limit+updated+for+{email}", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/users?error={quote(str(exc))}", status_code=303)


@app.get("/send-aliases", response_class=HTMLResponse)
async def send_aliases_page(request: Request):
    if redirect := require_auth(request):
        return redirect
    send_aliases.ensure_defaults()
    return render(
        request,
        "send_aliases.html",
        aliases=send_aliases.list_aliases(),
        users=mail.list_users(),
        message=request.query_params.get("msg"),
        error=request.query_params.get("error"),
    )


@app.post("/send-aliases/add")
async def send_aliases_add(
    request: Request,
    alias: str = Form(...),
    auth_user: str = Form(...),
):
    if redirect := require_auth(request):
        return redirect
    try:
        send_aliases.add_alias(alias, auth_user)
        docker_ops.apply_send_aliases()
        return RedirectResponse(f"/send-aliases?msg=Send+alias+{alias}+added", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/send-aliases?error={quote(str(exc))}", status_code=303)


@app.post("/send-aliases/delete")
async def send_aliases_delete(request: Request, alias: str = Form(...)):
    if redirect := require_auth(request):
        return redirect
    try:
        send_aliases.remove_alias(alias)
        docker_ops.apply_send_aliases()
        return RedirectResponse(f"/send-aliases?msg=Send+alias+{alias}+removed", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/send-aliases?error={quote(str(exc))}", status_code=303)


@app.get("/rate-limits", response_class=HTMLResponse)
async def rate_limits_page(request: Request):
    if redirect := require_auth(request):
        return redirect
    rate_limits.ensure_defaults()
    rate_limits.sync_lookup_files()
    return render(
        request,
        "rate_limits.html",
        tiers=rate_limits.list_tiers(),
        users=rate_limits.users_with_tiers(),
        message=request.query_params.get("msg"),
        error=request.query_params.get("error"),
    )


@app.post("/rate-limits/save")
async def rate_limits_save(request: Request):
    if redirect := require_auth(request):
        return redirect
    form = await request.form()
    try:
        levels = []
        for tier_id in rate_limits.TIER_ORDER:
            levels.append(
                {
                    "id": tier_id,
                    "name": form.get(f"tier_name_{tier_id}", tier_id),
                    "per_10m": form.get(f"tier_10m_{tier_id}", "1"),
                    "per_1h": form.get(f"tier_1h_{tier_id}", "1"),
                    "per_1d": form.get(f"tier_1d_{tier_id}", "1"),
                }
            )
        rate_limits.save_tiers(levels)
        docker_ops.apply_rate_limits()
        return RedirectResponse("/rate-limits?msg=Rate+limit+levels+saved", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/rate-limits?error={quote(str(exc))}", status_code=303)


@app.post("/services/restart")
async def services_restart(request: Request):
    if redirect := require_auth(request):
        return redirect
    try:
        names = docker_ops.restart_mail_services()
        return RedirectResponse(f"/?msg=Restarted:+{names}", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/?error={quote(str(exc))}", status_code=303)


@app.get("/firewall", response_class=HTMLResponse)
async def firewall_page(request: Request):
    if redirect := require_auth(request):
        return redirect
    firewall_bans.ensure_defaults()
    page = firewall_bans.list_blocked_page()
    return render(
        request,
        "firewall.html",
        manual=page["manual"],
        fail2ban=page["fail2ban"],
        whitelist=page["whitelist"],
        status=page["status"],
        message=request.query_params.get("msg"),
        error=request.query_params.get("error"),
    )


@app.post("/firewall/block")
async def firewall_block(
    request: Request,
    ip: str = Form(...),
    reason: str = Form(""),
):
    if redirect := require_auth(request):
        return redirect
    try:
        firewall_bans.add_block(ip, reason)
        return RedirectResponse(
            f"/firewall?msg=Blocked+{quote(ip)}+(sync+in+a+few+seconds)",
            status_code=303,
        )
    except Exception as exc:
        return RedirectResponse(f"/firewall?error={quote(str(exc))}", status_code=303)


@app.post("/firewall/unblock")
async def firewall_unblock(request: Request, ip: str = Form(...)):
    if redirect := require_auth(request):
        return redirect
    try:
        firewall_bans.remove_block(ip)
        return RedirectResponse(
            f"/firewall?msg=Unblocked+{quote(ip)}",
            status_code=303,
        )
    except Exception as exc:
        return RedirectResponse(f"/firewall?error={quote(str(exc))}", status_code=303)


@app.post("/firewall/whitelist/add")
async def firewall_whitelist_add(request: Request, ip: str = Form(...)):
    if redirect := require_auth(request):
        return redirect
    try:
        firewall_bans.add_whitelist(ip)
        return RedirectResponse(
            f"/firewall?msg=Whitelisted+{quote(ip)}",
            status_code=303,
        )
    except Exception as exc:
        return RedirectResponse(f"/firewall?error={quote(str(exc))}", status_code=303)


@app.post("/firewall/whitelist/remove")
async def firewall_whitelist_remove(request: Request, ip: str = Form(...)):
    if redirect := require_auth(request):
        return redirect
    try:
        firewall_bans.remove_whitelist(ip)
        return RedirectResponse(
            f"/firewall?msg=Removed+{quote(ip)}+from+whitelist",
            status_code=303,
        )
    except Exception as exc:
        return RedirectResponse(f"/firewall?error={quote(str(exc))}", status_code=303)


@app.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request):
    if redirect := require_auth(request):
        return redirect

    log_type = request.query_params.get("type", "main")
    if log_type not in logs.LOG_FILES:
        log_type = "main"

    lines = int(request.query_params.get("lines", logs.DEFAULT_LINES))
    query = request.query_params.get("q", "").strip()
    info = logs.read_log_tail(log_type, lines=lines, query=query)

    return render(
        request,
        "logs.html",
        log_type=log_type,
        log_types=logs.list_log_types(),
        lines=lines,
        query=query,
        info=info,
        message=request.query_params.get("msg"),
        error=request.query_params.get("error"),
    )


@app.get("/logs/data")
async def logs_data(request: Request):
    if redirect := require_auth(request):
        return redirect

    log_type = request.query_params.get("type", "main")
    if log_type not in logs.LOG_FILES:
        log_type = "main"

    lines = int(request.query_params.get("lines", logs.DEFAULT_LINES))
    query = request.query_params.get("q", "").strip()
    return logs.read_log_tail(log_type, lines=lines, query=query)


@app.post("/logs/clear")
async def logs_clear(request: Request):
    if redirect := require_auth(request):
        return redirect
    try:
        cleared = logs.clear_logs()
        names = ", ".join(cleared)
        return RedirectResponse(f"/logs?msg=Cleared:+{quote(names)}", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/logs?error={quote(str(exc))}", status_code=303)
