import asyncio
import html
import logging
import os
from typing import Any

import httpx


BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
REPORT_CHAT_ID = os.getenv("REPORT_CHAT_ID", "").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY", "").strip()
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
SUPABASE_API_KEY = SUPABASE_SECRET_KEY or SUPABASE_SERVICE_ROLE_KEY
ADMIN_TELEGRAM_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_TELEGRAM_IDS", "").split(",")
    if value.strip().isdigit()
}
CHANNEL_ID = os.getenv("CHANNEL_ID", "").strip()
DELETE_BUSINESS_COMMANDS = os.getenv("DELETE_BUSINESS_COMMANDS", "true").lower() == "true"
AFFILIATES_SETTING = os.getenv("AFFILIATES_ENABLED", "false").strip().lower()
if AFFILIATES_SETTING not in ("true", "false"):
    raise RuntimeError("AFFILIATES_ENABLED debe ser true o false.")
AFFILIATES_ENABLED = AFFILIATES_SETTING == "true"

if not BOT_TOKEN:
    raise RuntimeError("Falta la variable TELEGRAM_BOT_TOKEN.")
if not REPORT_CHAT_ID:
    raise RuntimeError("Falta la variable REPORT_CHAT_ID.")
if not ADMIN_TELEGRAM_IDS:
    raise RuntimeError("Configura al menos un ID en ADMIN_TELEGRAM_IDS.")
if not SUPABASE_URL or not SUPABASE_API_KEY:
    raise RuntimeError("Faltan SUPABASE_URL o SUPABASE_SECRET_KEY.")


class TokenRedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace(BOT_TOKEN, "[REDACTED]")


logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
for handler in logging.getLogger().handlers:
    handler.setFormatter(TokenRedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logger = logging.getLogger("cryptosniffer-business-bot")

TELEGRAM_API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"
SUPABASE_RPC_URL = (
    f"{SUPABASE_URL}/rest/v1/rpc/"
    + ("admin_manage_customer_once" if AFFILIATES_ENABLED else "admin_manage_customer")
)
POLL_SECONDS = 25
POLL_RETRY_SECONDS = 3

HELP_TEXT = (
    "<b>Comandos de administración</b>\n"
    "/id — enviar los datos del cliente al grupo privado\n"
    "/video — enviar una alerta con el perfil del cliente\n"
    "/estado — consultar plan, vencimiento y prueba gratis\n"
    "/activar btc|pro|full — registrar y activar un plan pagado\n"
    "/quitargratis — bloquear la prueba gratis\n"
    "/pruebagratis — volver a permitir la prueba gratis\n"
    "/quitarplan ahora — quitar el plan actual y conservar la cola\n"
    "/quitarplan todo — quitar el plan y cancelar accesos futuros\n"
    "/quitarplan vencimiento — conservar el plan hasta su vencimiento y cancelar la cola\n"
    "/ban — bloquear al cliente del canal configurado\n"
    "/ayuda — mostrar esta lista"
)


class APIError(RuntimeError):
    pass


class AffiliateRPCError(RuntimeError):
    pass


def supabase_auth_headers() -> dict[str, str]:
    headers = {
        "apikey": SUPABASE_API_KEY,
        "Content-Type": "application/json",
    }
    if not SUPABASE_API_KEY.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {SUPABASE_API_KEY}"
    return headers


def parse_command(text: str) -> tuple[str, list[str]] | None:
    parts = text.strip().split()
    if not parts or not parts[0].startswith("/"):
        return None

    command = parts[0][1:].split("@", 1)[0].lower()
    return command, parts[1:]


def customer_details(chat: dict[str, Any]) -> tuple[int, str, str]:
    chat_id = chat.get("id")
    if not isinstance(chat_id, int) or chat_id <= 0:
        raise ValueError("No se pudo identificar el chat privado del cliente.")

    name = " ".join(
        part.strip()
        for part in (chat.get("first_name"), chat.get("last_name"))
        if isinstance(part, str) and part.strip()
    ) or "Sin nombre visible"
    username = chat.get("username")
    username = f"@{username}" if isinstance(username, str) and username else "No disponible"
    return chat_id, name, username


async def telegram_call(
    client: httpx.AsyncClient,
    method: str,
    payload: dict[str, Any],
) -> Any:
    response = await client.post(f"{TELEGRAM_API_URL}/{method}", json=payload)
    try:
        body = response.json()
    except ValueError as error:
        raise APIError(f"Telegram devolvió una respuesta inválida ({response.status_code}).") from error

    if not response.is_success or not body.get("ok"):
        description = body.get("description", f"HTTP {response.status_code}")
        raise APIError(f"Telegram {method}: {description}")
    return body.get("result")


async def supabase_action(
    client: httpx.AsyncClient,
    *,
    action: str,
    customer_id: int,
    name: str,
    username: str,
    admin_id: int,
    plan: str | None = None,
    mode: str | None = None,
    payment_ref: str | None = None,
    update_id: int | None = None,
) -> dict[str, Any]:
    payload = {
        "p_action": action,
        "p_telegram_id": customer_id,
        "p_first_name": name,
        "p_username": username.removeprefix("@") if username != "No disponible" else None,
        "p_admin_id": admin_id,
        "p_plan": plan,
        "p_mode": mode,
        "p_payment_ref": payment_ref,
    }
    if AFFILIATES_ENABLED:
        if not isinstance(update_id, int) or update_id < 0:
            raise AffiliateRPCError("Falta el identificador de actualización de Telegram.")
        payload["p_update_id"] = update_id
    response = await client.post(
        SUPABASE_RPC_URL,
        headers=supabase_auth_headers(),
        json=payload,
    )
    try:
        result = response.json()
    except ValueError as error:
        if AFFILIATES_ENABLED:
            raise AffiliateRPCError("Supabase devolvió una respuesta inválida.") from error
        raise APIError(f"Supabase devolvió una respuesta inválida ({response.status_code}).") from error

    if not response.is_success:
        if AFFILIATES_ENABLED:
            raise AffiliateRPCError(
                f"No se pudo confirmar la operación en Supabase (HTTP {response.status_code})."
            )
        if isinstance(result, dict):
            message = result.get("message") or result.get("hint") or "Error de Supabase."
        else:
            message = "Error de Supabase."
        raise APIError(str(message))

    if isinstance(result, list) and result and isinstance(result[0], dict):
        result = result[0]
    if isinstance(result, dict):
        if AFFILIATES_ENABLED and not isinstance(result.get("status"), str):
            raise AffiliateRPCError("Supabase no confirmó el resultado de la operación.")
        return result
    if AFFILIATES_ENABLED:
        raise AffiliateRPCError("Supabase no confirmó el resultado de la operación.")
    return {"result": result}


def format_customer_report(
    title: str,
    customer_id: int,
    name: str,
    username: str,
    extra: str = "",
) -> str:
    lines = [
        f"<b>{html.escape(title)}</b>",
        f"<b>Nombre:</b> {html.escape(name)}",
        f"<b>Usuario:</b> {html.escape(username)}",
        f"<b>ID:</b> <code>{customer_id}</code>",
    ]
    if extra:
        lines.append(extra)
    return "\n".join(lines)


async def send_report(
    client: httpx.AsyncClient,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "chat_id": REPORT_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    await telegram_call(client, "sendMessage", payload)


async def delete_business_command(
    client: httpx.AsyncClient,
    business_connection_id: str,
    message_id: int,
) -> None:
    if not DELETE_BUSINESS_COMMANDS:
        return
    await telegram_call(
        client,
        "deleteBusinessMessages",
        {
            "business_connection_id": business_connection_id,
            "message_ids": [message_id],
        },
    )


def admin_action_from_command(
    command: str,
    args: list[str],
) -> tuple[str, dict[str, str | None]] | None:
    if command == "estado" and not args:
        return "status", {}
    if command == "activar" and len(args) in (1, 2):
        plan = args[0].lower()
        if plan in {"btc", "pro", "full"}:
            return "activate", {
                "plan": plan,
                "payment_ref": args[1] if len(args) == 2 else None,
            }
    if command == "quitargratis" and not args:
        return "block_trial", {}
    if command == "pruebagratis" and not args:
        return "allow_trial", {}
    if command == "quitarplan" and len(args) == 1:
        modes = {
            "ahora": "revoke_now_keep_queue",
            "todo": "revoke_now_cancel_queue",
            "vencimiento": "keep_until_expiry_cancel_queue",
        }
        mode = modes.get(args[0].lower())
        if mode:
            return "revoke_plan", {"mode": mode}
    return None


def result_description(action: str, result: dict[str, Any]) -> str:
    status = result.get("status", "completed")
    plan = result.get("plan")
    expires = result.get("plan_expires_at") or result.get("access_expires_at")
    starts = result.get("access_starts_at")

    status_labels = {
        "ok": "Estado consultado",
        "activated": "Plan activado ahora",
        "scheduled": "Plan agregado a la cola",
        "trial_blocked": "Prueba gratis bloqueada",
        "trial_allowed": "Prueba gratis permitida",
        "revoke_now_keep_queue": "Plan retirado; se conserva la cola pagada",
        "revoke_now_cancel_queue": "Plan retirado y accesos futuros cancelados",
        "keep_until_expiry_cancel_queue": "Plan vigente hasta su vencimiento; cola cancelada",
    }
    descriptions = {
        "status": "Consulta de estado",
        "activate": "Activación manual registrada",
        "block_trial": "Prueba gratis bloqueada",
        "allow_trial": "Prueba gratis permitida",
        "revoke_plan": "Cambio de plan procesado",
    }
    lines = [f"<b>{descriptions.get(action, 'Acción procesada')}</b>"]
    lines.append(f"Resultado: <b>{html.escape(status_labels.get(status, str(status)))}</b>")
    if plan:
        lines.append(f"Plan: <b>{html.escape(str(plan))}</b>")
    if starts:
        lines.append(f"Inicio programado: <code>{html.escape(str(starts))}</code>")
    if expires:
        lines.append(f"Vencimiento: <code>{html.escape(str(expires))}</code>")
    if result.get("trial_used") is not None:
        lines.append(f"Prueba usada: <b>{'Sí' if result['trial_used'] else 'No'}</b>")
    queued_plans = result.get("queued_plans")
    if isinstance(queued_plans, list):
        lines.append(f"Planes pendientes: <b>{len(queued_plans)}</b>")
        for queued_plan in queued_plans:
            if not isinstance(queued_plan, dict):
                continue
            queued_name = html.escape(str(queued_plan.get("plan", "Plan")))
            queued_start = html.escape(str(queued_plan.get("starts_at", "sin fecha")))
            queued_end = html.escape(str(queued_plan.get("expires_at", "sin fecha")))
            lines.append(f"• {queued_name}: {queued_start} → {queued_end}")
    if result.get("cancelled_queued_orders") is not None:
        lines.append(
            "Planes futuros cancelados: "
            f"<b>{html.escape(str(result['cancelled_queued_orders']))}</b>"
        )
    if result.get("amount_usd") is not None:
        lines.append(f"Pago registrado: <b>${html.escape(str(result['amount_usd']))} USD</b>")
    if result.get("order_id"):
        lines.append(f"Orden: <code>{html.escape(str(result['order_id']))}</code>")
    return "\n".join(lines)


async def process_business_message(
    client: httpx.AsyncClient,
    update: dict[str, Any],
) -> None:
    message = update.get("business_message")
    if not isinstance(message, dict):
        return

    business_connection_id = message.get("business_connection_id")
    sender = message.get("from")
    chat = message.get("chat")
    text = message.get("text")
    message_id = message.get("message_id")

    if (
        not isinstance(business_connection_id, str)
        or not isinstance(sender, dict)
        or not isinstance(chat, dict)
        or not isinstance(text, str)
        or not isinstance(message_id, int)
    ):
        return

    parsed = parse_command(text)
    if parsed is None:
        return
    command, args = parsed

    admin_id = sender.get("id")
    if not isinstance(admin_id, int):
        logger.warning("Ignoring /%s: Business message has no numeric sender ID.", command)
        return
    if admin_id not in ADMIN_TELEGRAM_IDS:
        logger.warning(
            "Ignoring /%s from unconfigured sender_id=%s; check ADMIN_TELEGRAM_IDS.",
            command,
            admin_id,
        )
        return

    logger.info(
        "Processing Business command /%s from admin_id=%s for chat_id=%s.",
        command,
        admin_id,
        chat.get("id"),
    )

    if chat.get("type") != "private":
        await send_report(client, "<b>Comando rechazado:</b> úsalo en un chat privado de Business con el cliente.")
        return

    try:
        customer_id, name, username = customer_details(chat)
    except ValueError as error:
        await send_report(client, f"<b>Error:</b> {html.escape(str(error))}")
        return

    report: str
    report_markup: dict[str, Any] | None = None
    if command == "ayuda" and not args:
        report = HELP_TEXT
    elif command == "id" and not args:
        report = format_customer_report("Datos del cliente", customer_id, name, username)
    elif command == "video" and not args:
        report = format_customer_report(
            "Alerta: solicitar evidencia",
            customer_id,
            name,
            username,
        )
        profile_url = (
            f"https://t.me/{username[1:]}"
            if username.startswith("@")
            else f"tg://user?id={customer_id}"
        )
        report_markup = {
            "inline_keyboard": [[{"text": "Abrir perfil", "url": profile_url}]]
        }
    elif command == "ban" and not args:
        channel_id = CHANNEL_ID
        if not channel_id:
            report = "<b>No se pudo bloquear:</b> falta configurar CHANNEL_ID."
        else:
            try:
                await telegram_call(
                    client,
                    "banChatMember",
                    {"chat_id": channel_id, "user_id": customer_id},
                )
                report = format_customer_report(
                    "Cliente bloqueado del canal",
                    customer_id,
                    name,
                    username,
                )
            except APIError as error:
                report = f"<b>No se pudo bloquear al cliente:</b> {html.escape(str(error))}"
    else:
        action_data = admin_action_from_command(command, args)
        if action_data is None:
            known_commands = {
                "estado", "activar", "quitargratis", "pruebagratis", "quitarplan"
            }
            if command not in known_commands:
                return
            usage = {
                "estado": "/estado",
                "activar": "/activar btc|pro|full [referencia]",
                "quitargratis": "/quitargratis",
                "pruebagratis": "/pruebagratis",
                "quitarplan": "/quitarplan ahora|todo|vencimiento",
            }[command]
            report = f"<b>Uso incorrecto.</b>\nFormato: <code>{html.escape(usage)}</code>"
            try:
                await delete_business_command(client, business_connection_id, message_id)
            except APIError as error:
                report += f"\n\n<b>Aviso:</b> no se pudo borrar el comando: {html.escape(str(error))}"
            await send_report(client, report)
            return
        action, values = action_data
        try:
            result = await supabase_action(
                client,
                action=action,
                customer_id=customer_id,
                name=name,
                username=username,
                admin_id=admin_id,
                plan=values.get("plan"),
                mode=values.get("mode"),
                payment_ref=values.get("payment_ref"),
                update_id=update.get("update_id"),
            )
            report = (
                f"{result_description(action, result)}\n\n"
                f"{format_customer_report('Cliente', customer_id, name, username)}"
            )
        except APIError as error:
            report = (
                f"<b>No se pudo ejecutar /{html.escape(command)}:</b>\n"
                f"{html.escape(str(error))}"
            )

    try:
        await delete_business_command(client, business_connection_id, message_id)
    except APIError as error:
        report += f"\n\n<b>Aviso:</b> no se pudo borrar el comando: {html.escape(str(error))}"

    await send_report(client, report, reply_markup=report_markup)
    logger.info("Report for Business command /%s sent to the report group.", command)


async def run() -> None:
    timeout = httpx.Timeout(35.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        webhook = await telegram_call(client, "getWebhookInfo", {})
        if webhook and webhook.get("url"):
            raise RuntimeError(
                "Este bot tiene un webhook activo; desactívalo antes de usar el polling de Railway."
            )

        offset: int | None = None
        allowed_updates = ["business_connection", "business_message"]
        logger.info("Worker listo; esperando comandos de Telegram Business.")

        while True:
            payload: dict[str, Any] = {
                "timeout": POLL_SECONDS,
                "allowed_updates": allowed_updates,
            }
            if offset is not None:
                payload["offset"] = offset

            try:
                updates = await telegram_call(client, "getUpdates", payload)
                for update in updates or []:
                    update_id = update.get("update_id")
                    if not AFFILIATES_ENABLED and isinstance(update_id, int):
                        offset = update_id + 1

                    if "business_connection" in update:
                        connection = update["business_connection"]
                        connection_user = connection.get("user", {})
                        logger.info(
                            "Business connection update: enabled=%s owner_id=%s",
                            connection.get("is_enabled"),
                            connection_user.get("id") if isinstance(connection_user, dict) else None,
                        )
                    elif "business_message" in update:
                        logger.info(
                            "Business message update received: update_id=%s",
                            update_id,
                        )
                        try:
                            await process_business_message(client, update)
                        except Exception as error:
                            if AFFILIATES_ENABLED and not isinstance(
                                error, (httpx.HTTPError, APIError, AffiliateRPCError)
                            ):
                                raise
                            logger.exception("No se pudo procesar una actualización de Business.")
                            if AFFILIATES_ENABLED:
                                await asyncio.sleep(POLL_RETRY_SECONDS)
                                break
                            try:
                                await send_report(
                                    client,
                                    "<b>Error:</b> no se pudo procesar un comando. Revisa los logs de Railway.",
                                )
                            except Exception:
                                logger.exception("Tampoco se pudo enviar el aviso al grupo privado.")
                    else:
                        logger.warning(
                            "Ignoring unexpected Telegram update: update_id=%s keys=%s",
                            update_id,
                            sorted(update.keys()),
                        )
                    if AFFILIATES_ENABLED and isinstance(update_id, int):
                        offset = update_id + 1
            except (httpx.HTTPError, APIError):
                logger.exception("Error consultando Telegram; se reintentará.")
                await asyncio.sleep(POLL_RETRY_SECONDS)


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Bot detenido.")
