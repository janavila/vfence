"""Limited, local operator commands over the Base's existing serial reader."""
from __future__ import annotations

import asyncio
import re

COMMANDS = {
    "ping <id> [token]": "Envia PING LoRa; ID de 1 a 254, token opcional de 0 a 65535.",
    "status": "Consulta o estado do gateway.",
    "radio": "Consulta a configuração do rádio LoRa.",
    "help": "Lista os comandos disponíveis.",
}

# Both the console and the HTTP endpoint use the same event loop and lock.
_manual_lock = asyncio.Lock()


class ManualCommandError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def parse_command(text: str) -> tuple[str, dict]:
    """Whitelist commands, never pass raw user input to the serial port."""
    if len(text) > 80 or "\r" in text or "\n" in text:
        raise ManualCommandError(422, "Informe um único comando de até 80 caracteres.")
    words = text.strip().lower().split()
    if not words:
        raise ManualCommandError(422, "Informe um comando. Use help.")
    name, *args = words
    if name == "ping":
        if len(args) not in (1, 2) or any(not re.fullmatch(r"[0-9]{1,5}", x) for x in args):
            raise ManualCommandError(422, "Uso: ping <id> [token].")
        collar_id = int(args[0])
        if not 1 <= collar_id <= 254:
            raise ManualCommandError(422, "ID da coleira deve estar entre 1 e 254.")
        fields = {"collarId": collar_id}
        if len(args) == 2:
            token = int(args[1])
            if not 0 <= token <= 65535:
                raise ManualCommandError(422, "Token deve estar entre 0 e 65535.")
            fields["token"] = token
        return "PING", fields
    if name in ("status", "radio", "help") and not args:
        return {"status": "GET_STATUS", "radio": "GET_RADIO", "help": "HELP"}[name], {}
    raise ManualCommandError(422, "Comando inválido. Use help.")


async def execute_manual_command(reader, text: str) -> dict:
    command, fields = parse_command(text)
    if command == "HELP":
        return {"ok": True, "command": command, "message": "Comandos disponíveis.", "commands": COMMANDS}
    if reader.config.mock_serial:
        raise ManualCommandError(503, "Gateway em modo simulado; nenhum pacote real será transmitido.")
    if reader.state.status != "online":
        raise ManualCommandError(503, "Gateway offline. Conecte ou reconecte o gateway.")
    if _manual_lock.locked():
        raise ManualCommandError(409, "Já existe um comando manual em andamento. Aguarde.")
    async with _manual_lock:
        # State and radio reports are emitted separately from command_response.
        attribute = {"GET_STATUS": "gateway_state", "GET_RADIO": "radio_config"}.get(command)
        previous = getattr(reader, attribute, None) if attribute else None
        generation = reader.serial_generation
        try:
            response = await reader.send_gateway_command(command, timeout_seconds=5.0, **fields)
        except TimeoutError as exc:
            raise ManualCommandError(504, "Sem resposta do gateway. Resultado desconhecido; não houve reenvio automático.") from exc
        except (OSError, ConnectionError) as exc:
            raise ManualCommandError(503, "Conexão serial indisponível. Confira o gateway antes de reenviar.") from exc
        if not isinstance(response, dict) or response.get("command") != command:
            raise ManualCommandError(502, "Resposta do gateway incompatível com o comando.")
        if response.get("ok") is not True:
            raise ManualCommandError(502, "Gateway recusou o comando: " + str(response.get("detail") or response.get("error") or "sem detalhe")[:150])

        result = {"ok": True, "command": command, "response": response}
        if command == "PING":
            result.update(fields)
            result["message"] = "PING aceito pelo gateway. Procure TX PING e RX PONG no monitor; o aceite não confirma a recepção pela coleira."
            if "token" not in fields:
                result["message"] += " Token gerado pelo gateway."
            return result

        # Wait briefly for the separate report without blocking the serial reader.
        deadline = asyncio.get_running_loop().time() + 2.0
        while reader.serial_generation == generation:
            report = getattr(reader, attribute, None)
            if report is not None and report is not previous:
                result["report"] = dict(report)
                break
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.05)
        if "report" in result:
            result["message"] = "Comando aceito; relatório observado após a consulta."
        else:
            result["message"] = "Comando aceito, mas ainda não foi observado um novo relatório."
        if command == "GET_STATUS":
            # The firmware emits individual collar reports asynchronously.
            result["last_known_collars"] = list(reader.collar_status.values())
            result["message"] += " Coleiras exibidas conforme o último estado conhecido pela Base."
        return result


def format_result(result: dict) -> str:
    import json
    lines = [result["message"]]
    if "commands" in result:
        lines.extend(f"  {key}: {value}" for key, value in result["commands"].items())
    else:
        lines.append(json.dumps({k: v for k, v in result.items() if k != "message"}, ensure_ascii=False, indent=2))
    return "\n".join(lines)
