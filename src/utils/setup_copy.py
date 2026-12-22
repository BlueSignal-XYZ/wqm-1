"""
Every sentence on the port-80 Wi-Fi page (install plan §4), English and Spanish.

``en`` and ``es`` hold the same keys; ``tests/test_setup_page.py`` fails the
build if they drift. The sentences come from the install spec
(``marketplace/docs/operations/wqm1-install-spec.md``: B3, B7, C3, C4, C6,
C7, D3–D7). Customer-facing words go past AIR and MARKET before the Captain
merges a change here.

Reason codes are the ``utils.netctl._STATION_FAIL`` kinds plus
``no_bluesignal``, ``interrupted`` and ``internal_error``. The page shows
the sentence for the phone's language; it never builds a sentence from
parts it was not given.
"""

from __future__ import annotations

en: dict[str, str] = {
    "lang": "en",
    "title": "Set up Wi-Fi",
    "lead": "Pick the home Wi-Fi and type its password.",
    "stay_connected": "If your phone asks, tap Keep or Stay connected.",
    "unit_id": "Unit ID",
    "copy_id": "Copy ID",
    "copied": "Copied",
    "copy_failed": "Select the ID and copy it",
    "copy_cloud_failed": "Select the Cloud link and copy it",
    "copy_cloud": "Copy Cloud link",
    "cloud_register": "Add in BlueSignal Cloud",
    "cloud_link": "cloud.bluesignal.xyz",
    "cloud_next": (
        "Once this sheet closes, paste the Cloud link in your browser. "
        "This sheet cannot open Cloud while you are on BlueSignal Setup."
    ),
    "networks": "Wi-Fi networks",
    "other": "Other network (type its name)",
    "name_label": "Network name",
    "password_label": "Password",  # nosec B105 - a sentence
    "show_password": "Show password",  # nosec B105 - a sentence
    "keep_space": "The password really ends with a space",
    "connect": "Connect",
    "rescan": "Rescan",
    "rescanning": "Looking for networks…",
    "rescan_failed": "Couldn't refresh the list. Type the network name if yours isn't here.",
    "none_found": "No networks found yet. Tap Rescan, or type the network name.",
    "only_24": (
        "This scan did not hear a 2.4 GHz network. "
        "You can still pick a name from the list, or type it."
    ),
    "hidden_nearby": "A hidden network is in range. Type its name.",
    "weak": "Weak here. Readings may drop. Move the router or add an extender.",
    "phone_hotspot": "This looks like a phone hotspot. The unit goes offline when you leave.",
    "open_network": (
        "This network is open. If it has a sign-in page, the unit can't use it. "
        "A network with a normal password works."
    ),
    "drop_warning": "Your phone leaves this network when you tap Connect.",
    "joining": "Connecting to {ssid}.",
    "busy": "The unit is already connecting to {ssid}.",
    "handover_title": "Connecting to {ssid}",
    "handover_status": (
        "Your phone will switch back to your regular Wi-Fi in a moment. "
        "If it can't connect, BlueSignal Setup will reappear."
    ),
    "handover_away": "BlueSignal Setup is off now. This page updates if it comes back.",
    "handover_done": (
        "BlueSignal Setup has not come back, so the unit is most likely on {ssid}. "
        "Finish in BlueSignal Cloud."
    ),
    "joined": "{ssid} is connected. Finish in BlueSignal Cloud.",
    "pick_first": "Pick a network, or type its name.",
    "network_name_bad": "That network name can't be used. Pick one from the list.",
    "trailing_space": (
        "The password ends with a space. If it really does, tick the box below "
        "and tap Connect again."
    ),
    "password_needed": "Type the Wi-Fi password.",  # nosec B105 - a sentence
    "password_short": "A Wi-Fi password is 8 to 63 characters. This one is too short.",  # nosec B105 - a sentence
    "password_long": "A Wi-Fi password is 8 to 63 characters. This one is too long.",  # nosec B105 - a sentence
    "password_char": "The password has a character the unit can't type. Type it again.",  # nosec B105 - a sentence
    "band_soft": (
        "This scan only heard 5 GHz for that name. You can still join it. "
        "The unit uses 2.4 GHz when it can."
    ),
    "refused_band": (
        "This scan only heard 5 GHz for that name. You can still join it. "
        "The unit uses 2.4 GHz when it can."
    ),
    "refused_enterprise": (
        "That network needs a work login, not just a password. The unit can't join it."
    ),
    "refused_sae_only": (
        "That network is WPA3 only. Turn on WPA2/WPA3 in the router app, or use another network."
    ),
    "refused_wep": "That network uses old WEP security. The unit can't join it.",
    "wrong_password": "The password was not accepted.",  # nosec B105 - a sentence
    "not_found": "That network wasn't found. Move the unit closer to the router.",
    "no_dhcp": (
        "Your router didn't give the unit an address. Restart the router or check its device limit."
    ),
    "no_internet": "The unit joined, but the router isn't connected to the internet.",
    "no_association": (
        "The unit couldn't connect to that network. Move it closer to the router and try again."
    ),
    "device_unavailable": (
        "The unit's radio wasn't ready to join that network. Try again in a moment."
    ),
    "internal_error": "The unit hit an internal error while joining. Try again.",
    "invalid_ssid": "That network name can't be used. Pick one from the list.",
    "captive_sign_in": "This network needs a sign-in page the unit can't do.",
    "no_bluesignal": (
        "Your router may be blocking new devices. Approve it in the router app, "
        "then tap Connect again."
    ),
    "interrupted": "The last try didn't finish. Tap Connect again.",
    "try_again": "Couldn't reach the unit. Check you are on BlueSignal Setup and try again.",
    "not_here": "Nothing here.",
    "open_setup": "Open the Wi-Fi setup page",
    "bench_summary": "Bench / Testing",
    "bench_lead": (
        "Gives this SD card its own Unit ID so one Pi can stand in for several "
        "sites. Field installs leave this closed."
    ),
    "bench_new": "New bench unit ID",
    "bench_reset": "Reset to hardware serial",
    "bench_ssid": "Setup Wi-Fi name",
    "bench_deveui": "DevEUI",
    "bench_done": (
        "This card is now a new bench unit. Rejoin the setup Wi-Fi if the name changed."
    ),
    "bench_reset_done": "This card is back to the Pi hardware serial.",
    "bench_failed": "Could not change the Unit ID. Try again.",
}

es: dict[str, str] = {
    "lang": "es",
    "title": "Configurar el Wi-Fi",
    "lead": "Elija el Wi-Fi de la casa y escriba su contraseña.",
    "stay_connected": "Si su teléfono pregunta, toque Mantener o Seguir conectado.",
    "unit_id": "ID de la unidad",
    "copy_id": "Copiar ID",
    "copied": "Copiado",
    "copy_failed": "Seleccione el ID y cópielo",
    "copy_cloud_failed": "Seleccione el enlace de Cloud y cópielo",
    "copy_cloud": "Copiar enlace de Cloud",
    "cloud_register": "Agregar en BlueSignal Cloud",
    "cloud_link": "cloud.bluesignal.xyz",
    "cloud_next": (
        "Cuando se cierre esta pantalla, pegue el enlace de Cloud en su navegador. "
        "Esta pantalla no puede abrir Cloud mientras está en BlueSignal Setup."
    ),
    "networks": "Redes Wi-Fi",
    "other": "Otra red (escriba su nombre)",
    "name_label": "Nombre de la red",
    "password_label": "Contraseña",  # nosec B105 - a sentence
    "show_password": "Mostrar contraseña",  # nosec B105 - a sentence
    "keep_space": "La contraseña de verdad termina con un espacio",
    "connect": "Conectar",
    "rescan": "Buscar de nuevo",
    "rescanning": "Buscando redes…",
    "rescan_failed": ("No se pudo actualizar la lista. Si su red no aparece, escriba su nombre."),
    "none_found": "Todavía no se encontraron redes. Toque Buscar de nuevo o escriba el nombre.",
    "only_24": (
        "Este barrido no escuchó una red de 2.4 GHz. Aun así puede elegir un "
        "nombre de la lista o escribirlo."
    ),
    "hidden_nearby": "Hay una red oculta cerca. Escriba su nombre.",
    "weak": (
        "La señal es débil aquí. Las lecturas pueden fallar. "
        "Mueva el router o agregue un repetidor."
    ),
    "phone_hotspot": (
        "Parece el punto de acceso de un teléfono. La unidad se desconecta cuando usted se vaya."
    ),
    "open_network": (
        "Esta red está abierta. Si pide iniciar sesión en una página, la unidad no puede usarla. "
        "Una red con contraseña normal sí funciona."
    ),
    "drop_warning": "Su teléfono sale de esta red cuando toca Conectar.",
    "joining": "Conectando a {ssid}.",
    "busy": "La unidad ya se está conectando a {ssid}.",
    "handover_title": "Conectando a {ssid}",
    "handover_status": (
        "Su teléfono volverá a su Wi-Fi habitual en un momento. "
        "Si no puede conectarse, BlueSignal Setup volverá a aparecer."
    ),
    "handover_away": "BlueSignal Setup está apagada ahora. Esta página se actualiza si vuelve.",
    "handover_done": (
        "BlueSignal Setup no ha vuelto, así que lo más probable es que la unidad esté "
        "en {ssid}. Termine en BlueSignal Cloud."
    ),
    "joined": "{ssid} está conectada. Termine en BlueSignal Cloud.",
    "pick_first": "Elija una red o escriba su nombre.",
    "network_name_bad": "Ese nombre de red no se puede usar. Elija una de la lista.",
    "trailing_space": (
        "La contraseña termina con un espacio. Si de verdad es así, marque la casilla "
        "de abajo y toque Conectar otra vez."
    ),
    "password_needed": "Escriba la contraseña del Wi-Fi.",  # nosec B105 - a sentence
    "password_short": (  # nosec B105 - a sentence
        "Una contraseña de Wi-Fi tiene de 8 a 63 caracteres. Esta es demasiado corta."
    ),
    "password_long": (  # nosec B105 - a sentence
        "Una contraseña de Wi-Fi tiene de 8 a 63 caracteres. Esta es demasiado larga."
    ),
    "password_char": (  # nosec B105 - a sentence
        "La contraseña tiene un carácter que la unidad no puede escribir. Escríbala otra vez."
    ),
    "band_soft": (
        "Este barrido solo escuchó 5 GHz para ese nombre. Aun así puede conectarse. "
        "La unidad usa 2.4 GHz cuando puede."
    ),
    "refused_band": (
        "Este barrido solo escuchó 5 GHz para ese nombre. Aun así puede conectarse. "
        "La unidad usa 2.4 GHz cuando puede."
    ),
    "refused_enterprise": (
        "Esa red pide un usuario de trabajo, no solo una contraseña. La unidad no puede conectarse."
    ),
    "refused_sae_only": (
        "Esa red es solo WPA3. Active WPA2/WPA3 en la app del router o use otra red."
    ),
    "refused_wep": "Esa red usa la seguridad antigua WEP. La unidad no puede conectarse.",
    "wrong_password": "La contraseña no fue aceptada.",  # nosec B105 - a sentence
    "not_found": "No se encontró esa red. Acerque la unidad al router.",
    "no_dhcp": (
        "Su router no le dio una dirección a la unidad. "
        "Reinicie el router o revise su límite de dispositivos."
    ),
    "no_internet": "La unidad se conectó, pero el router no tiene internet.",
    "no_association": (
        "La unidad no pudo conectarse a esa red. Acérquela al router e intente otra vez."
    ),
    "device_unavailable": (
        "La radio de la unidad no estaba lista para unirse a esa red. "
        "Intente otra vez en un momento."
    ),
    "internal_error": "La unidad tuvo un error interno al conectarse. Intente otra vez.",
    "invalid_ssid": "Ese nombre de red no se puede usar. Elija una de la lista.",
    "captive_sign_in": "Esta red pide iniciar sesión en una página y la unidad no puede.",
    "no_bluesignal": (
        "Su router puede estar bloqueando dispositivos nuevos. Apruebe este en la app "
        "del router y toque Conectar otra vez."
    ),
    "interrupted": "El último intento no terminó. Toque Conectar otra vez.",
    "try_again": (
        "No se pudo llegar a la unidad. Revise que está en BlueSignal Setup e intente otra vez."
    ),
    "not_here": "Aquí no hay nada.",
    "open_setup": "Abrir la página de configuración del Wi-Fi",
    "bench_summary": "Banco / pruebas",
    "bench_lead": (
        "Da a esta tarjeta SD su propio ID de unidad para que un solo Pi cubra "
        "varios sitios. En el campo, deje esto cerrado."
    ),
    "bench_new": "Nuevo ID de unidad de banco",
    "bench_reset": "Volver al serial del hardware",
    "bench_ssid": "Nombre del Wi-Fi de configuración",
    "bench_deveui": "DevEUI",
    "bench_done": (
        "Esta tarjeta ahora es una unidad de banco nueva. "
        "Vuelva a unirse al Wi-Fi de configuración si el nombre cambió."
    ),
    "bench_reset_done": "Esta tarjeta volvió al serial del Pi.",
    "bench_failed": "No se pudo cambiar el ID de la unidad. Inténtelo de nuevo.",
}

LANGUAGES = {"en": en, "es": es}


def pick_language(accept_language: str) -> str:
    """``es`` when the phone prefers Spanish over English, else ``en`` (C9)."""
    best_lang, best_q = "en", -1.0
    for part in (accept_language or "").split(","):
        piece = part.strip()
        if not piece:
            continue
        tag, _, params = piece.partition(";")
        primary = tag.strip().lower().split("-", 1)[0]
        q = 1.0
        for param in params.split(";"):
            key, _, value = param.strip().partition("=")
            if key == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        if primary in LANGUAGES and q > best_q:
            best_lang, best_q = primary, q
    return best_lang


def copy_for(accept_language: str) -> dict[str, str]:
    return LANGUAGES[pick_language(accept_language)]
