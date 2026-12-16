"""Default connection instructions; operators may override every guide."""

HIDDIFY_INSTALL = "https://hiddify.com/app/How-to-install-Hiddify-app/"
HIDDIFY_USE = "https://hiddify.com/app/How-to-use-Hiddify-app/"
TV_HELP = "https://hiddify.com/app/Hiddify-on-Android-TV/"
PASSWALL = "https://github.com/Openwrt-Passwall/openwrt-passwall2"
XKEEN = "https://github.com/jameszeroX/XKeen/wiki"
XKEEN_MODELS = "https://github.com/jameszeroX/XKeen/wiki/Routers-Info"

COMMON = (
    "1. Откройте «Моя подписка». Скопируйте персональную ссылку подписки, "
    "если она доступна, или нажмите «Показать ключ» и скопируйте VLESS-ключ.\n"
    "2. В Hiddify нажмите + и добавьте профиль из буфера обмена "
    "или вручную вставьте ссылку.\n"
    "3. Выберите добавленный профиль и нажмите кнопку подключения. "
    "Если система запросит разрешение на VPN, подтвердите его. "
    "Откройте знакомый сайт и проверьте, что он загружается.\n"
    "4. Если подключение не получилось, проверьте интернет, срок подписки и дату "
    "на устройстве. После замены ключа добавьте новый профиль.\n\n"
    "Храните персональную ссылку, ключ и QR-код у себя. Если нужна помощь, "
    "сообщите поддержке модель устройства и текст ошибки.\n"
)

# key -> (button label, default copy). Router-specific entries are nested in
# the user menu, but are ordinary content items in the same admin editor.
GUIDES = {
    "guide_ios": (
        "iPhone / iPad",
        "iPhone и iPad\n\n"
        "Установите Hiddify из App Store, если приложение доступно в вашем регионе. "
        "Проверьте системные требования на странице разработчика.\n\n"
        + COMMON + "\nУстановка: " + HIDDIFY_INSTALL + "\nИспользование: " + HIDDIFY_USE,
    ),
    "guide_android": (
        "Android",
        "Android\n\n"
        "Установите Hiddify из официального магазина или релизов разработчика. "
        "Не используйте APK с неизвестных сайтов.\n\n"
        + COMMON + "\nУстановка: " + HIDDIFY_INSTALL + "\nИспользование: " + HIDDIFY_USE,
    ),
    "guide_windows": (
        "Windows",
        "Windows\n\n"
        "Скачайте установщик Hiddify для вашей архитектуры с официальной страницы. "
        "Закройте другие VPN перед подключением.\n\n"
        + COMMON + "\nУстановка: " + HIDDIFY_INSTALL + "\nИспользование: " + HIDDIFY_USE,
    ),
    "guide_macos": (
        "macOS",
        "macOS\n\n"
        "Установите Hiddify из официального источника для вашего Mac. "
        "Не отключайте системные проверки безопасности ради установки.\n\n"
        + COMMON + "\nУстановка: " + HIDDIFY_INSTALL + "\nИспользование: " + HIDDIFY_USE,
    ),
    "guide_linux": (
        "Linux",
        "Linux\n\n"
        "Выберите официальный пакет Hiddify для вашего дистрибутива и архитектуры. "
        "Проверьте системные требования.\n\n"
        + COMMON + "\nУстановка: " + HIDDIFY_INSTALL + "\nИспользование: " + HIDDIFY_USE,
    ),
    "guide_tv": (
        "Android TV / TV Box",
        "Android TV / TV Box\n\n"
        "1. Установите Hiddify на устройство с Android TV, если оно совместимо.\n"
        "2. На телефоне откройте «Моя подписка» и скопируйте персональную ссылку "
        "или нажмите «Показать ключ» и скопируйте VLESS-ключ.\n"
        "3. В Hiddify на телевизоре добавьте профиль вручную либо используйте "
        "официальную функцию передачи профиля с телефона (Send to TV), "
        "если она доступна в вашей версии. Используйте доверенную домашнюю сеть.\n"
        "4. Подключитесь и проверьте обычный сайт или приложение.\n"
        "Samsung Tizen, LG webOS и Apple TV не являются Android TV. "
        "Для них проверяйте отдельный совместимый клиент или подключение через роутер.\n"
        "Подробно: " + TV_HELP,
    ),
    "guide_router": (
        "Роутеры / другие ТВ",
        "Подключение через роутер\n\n"
        "Нужен роутер с совместимым клиентом VLESS + REALITY. "
        "Обычные поля WireGuard, OpenVPN, PPTP и L2TP не принимают наш ключ.\n"
        "Выберите бренд или прошивку ниже. Если модель не поддерживается, "
        "используйте отдельный VPN-роутер. "
        "Перед изменениями сохраните резервную копию настроек; "
        "не прошивайте устройство без проверки точной модели и ревизии.\n"
        "При настройке домашней сети сначала проверьте одно устройство. "
        "В поддержку можно отправить модель, ревизию и версию прошивки, "
        "но не ключ, QR-код или ссылку подписки.",
    ),
    "guide_openwrt": (
        "OpenWrt",
        "OpenWrt\n\n"
        "1. Проверьте поддержку вашей модели, версию OpenWrt, архитектуру "
        "и свободное место. Сохраните настройки роутера.\n"
        "2. По документации PassWall2 установите совместимые пакеты LuCI "
        "и Xray-core для вашей версии прошивки из источника проекта.\n"
        "3. В разделе узлов PassWall2 добавьте VLESS-профиль из личного ключа "
        "или введите его параметры, если импорт в вашей версии недоступен. "
        "Проверьте поддержку REALITY и Vision в установленном ядре.\n"
        "4. Выберите узел для нужного устройства, сохраните настройки, "
        "включите клиент и проверьте доступ. При сбое выключите клиент "
        "или восстановите предыдущие настройки.\n"
        "Не используйте онлайн-конвертеры для приватного ключа.\n"
        "Документация: " + PASSWALL,
    ),
    "guide_keenetic": (
        "Keenetic / Netcraze",
        "Keenetic / Netcraze\n\n"
        "1. Сверьте точную модель и архитектуру со списком XKeen. "
        "Не все модели поддерживают Entware и нужное ядро.\n"
        "2. Сохраните настройки. Установите Entware и XKeen с Xray "
        "по документации для своей модели.\n"
        "3. В клиентской конфигурации Xray используйте параметры своего VLESS + REALITY "
        "профиля. Это не профиль встроенного WireGuard/OpenVPN. "
        "Не загружайте личный ключ в сторонний веб-конвертер.\n"
        "4. Проверьте конфигурацию по инструкции XKeen, включите клиент "
        "сначала для тестового устройства, затем проверьте обычные сайты. "
        "При сбое остановите XKeen и верните прежние настройки.\n"
        "Модели: " + XKEEN_MODELS + "\nДокументация: " + XKEEN,
    ),
    "guide_other_router": (
        "TP-Link / ASUS / MikroTik / другие",
        "Другие роутеры и Smart TV\n\n"
        "Совместимость зависит от модели, аппаратной ревизии и прошивки, "
        "а не только от производителя. Если прошивка не поддерживает клиент "
        "VLESS + REALITY, импорт ключа напрямую невозможен.\n"
        "Варианты: совместимый VPN-клиент на самом устройстве, "
        "отдельный совместимый роутер/шлюз или поддерживаемая прошивка "
        "после проверки конкретной модели. Не устанавливайте случайные "
        "прошивки и не меняйте параметры WAN без резервной копии.\n"
        "Напишите в поддержку модель, аппаратную ревизию и версию прошивки. "
        "Для телевизора укажите его ОС. Мы не обещаем совместимость "
        "до проверки конкретного устройства.",
    ),
}

# Manufacturer-specific decision paths. Do not promise that a vendor's
# stock VPN client implements VLESS; use the actual firmware/model.
OPENWRT_MODELS = "https://openwrt.org/toh/start"
OPENWRT_SELECTOR = "https://firmware-selector.openwrt.org/"
GATEWAY = (
    "Если встроенного VLESS + REALITY нет, используйте отдельный совместимый "
    "роутер с OpenWrt/PassWall2 или Keenetic/XKeen. Подключите его WAN-порт "
    "кабелем к LAN основного роутера, настройте отдельную LAN-подсеть и Wi-Fi "
    "по инструкции нового устройства. Подключите к нему только тестовый телефон "
    "и проверьте доступ, затем подключайте остальные устройства. Основной "
    "роутер можно оставить без изменений; для отката вернитесь к его Wi-Fi."
)
OPENWRT_PATH = (
    "Если хотите использовать сам роутер, найдите точную модель и аппаратную "
    "ревизию в таблице OpenWrt. Проверьте способ установки и восстановления. "
    "Только при явной совместимости можно перейти на OpenWrt и выполнить "
    "инструкцию OpenWrt в этом боте. Не используйте образ похожей модели. "
    "Таблица: " + OPENWRT_MODELS
)
CHECK = (
    "\n\nПроверка: сначала обычный сайт, затем внешний IP, DNS, IPv6 и "
    "повторное подключение. Если часть трафика идёт напрямую, проверьте "
    "правила маршрутизации и DNS; не отключайте защиту наугад. "
    "При проблемах сообщите модели, ревизии и прошивки в поддержку. "
    "Не передавайте ключ или ссылку подписки."
)


def vendor_guide(name: str, setup: str, *, openwrt: bool = True, docs: str = "") -> str:
    return (
        name + "\n\n"
        "1. Откройте веб-панель или фирменное приложение. Запишите точную модель, "
        "аппаратную ревизию и версию прошивки, сохраните настройки.\n"
        "2. " + setup + "\n"
        "3. " + (OPENWRT_PATH + "\n4. " if openwrt else "") + GATEWAY
        + ("\n\nДокументация: " + docs if docs else "") + CHECK
    )


GUIDES.update({
    "guide_tplink": (
        "TP-Link / Deco",
        vendor_guide(
            "TP-Link Archer / TL-WR / Deco",
            "В Archer откройте VPN Client в веб-панели, в Deco — раздел VPN "
            "в приложении. Стандартные WireGuard/OpenVPN/PPTP/L2TP не принимают "
            "наш VLESS-ключ. Для Deco не предполагайте поддержку OpenWrt.",
            docs="https://www.tp-link.com/us/support/faq/3135/ "
                 "https://www.tp-link.com/nordic/support/faq/3642/",
        ),
    ),
    "guide_asus": (
        "ASUS / Merlin",
        vendor_guide(
            "ASUS / Asuswrt / Asuswrt-Merlin",
            "В ASUS откройте VPN Client или VPN Fusion. Обычные профили "
            "WireGuard/OpenVPN не подходят. Merlin сам по себе не означает "
            "наличие клиента REALITY; отдельный совместимый пакет требует "
            "проверки архитектуры, версии и ресурсов.",
            docs="https://www.asus.com/support/faq/1048282/",
        ),
    ),
    "guide_xiaomi": (
        "Xiaomi / Redmi",
        vendor_guide(
            "Xiaomi / Redmi / Mi Router",
            "Проверьте доступные протоколы в панели Mi Router. Даже одинаковые "
            "торговые названия могут иметь разные чипы и ревизии. Если есть "
            "только обычный VPN-клиент, VLESS туда не импортируется.",
            docs="https://toh.openwrt.org/?brand=xiaomi&view=normal",
        ),
    ),
    "guide_mikrotik": (
        "MikroTik",
        vendor_guide(
            "MikroTik RouterOS",
            "В WinBox/WebFig откройте System / Resources и Packages. "
            "WireGuard и OpenVPN RouterOS не принимают VLESS. На совместимых "
            "RouterOS 7 возможен отдельный Linux-контейнер с Xray, но для "
            "него нужны поддерживаемая архитектура, память, хранилище и "
            "настройка сети контейнера. Не включайте контейнеры вслепую; "
            "для большинства пользователей проще отдельный шлюз.",
            openwrt=False,
            docs="https://help.mikrotik.com/docs/spaces/ROS/pages/84901929/Container",
        ),
    ),
    "guide_glinet": (
        "GL.iNet",
        vendor_guide(
            "GL.iNet (Beryl / Flint / Slate / Brume и другие)",
            "В штатной панели VPN Client Profile обычно доступен "
            "OpenVPN/WireGuard, не наш VLESS. Если установлен совместимый "
            "OpenWrt с LuCI и доступными пакетами, настройте PassWall2 "
            "по инструкции OpenWrt. Не смешивайте пакеты от разных прошивок.",
            docs="https://docs.gl-inet.com/router/en/4/interface_guide/vpn_client_profile/",
        ),
    ),
    "guide_huawei": (
        "Huawei / HONOR",
        vendor_guide(
            "Huawei / HONOR (включая LTE/5G)",
            "В веб-панели или AI Life проверьте, есть ли клиент VLESS + REALITY. "
            "Настройки VPN-сервера или VPN passthrough не являются клиентом. "
            "На закрытой прошивке не пытайтесь вставить VLESS в поля L2TP/PPTP.",
        ),
    ),
    "guide_dlink": (
        "D-Link / Zyxel",
        vendor_guide(
            "D-Link / Zyxel (не Keenetic)",
            "Откройте настройки VPN и проверьте список клиентских протоколов. "
            "Zyxel Keenetic относится к отдельной инструкции только если "
            "конкретное устройство поддерживает Entware/XKeen. "
            "Обычные IPsec/OpenVPN/WireGuard не принимают VLESS.",
        ),
    ),
    "guide_tenda": (
        "Tenda / Mercusys",
        vendor_guide(
            "Tenda / Mercusys / Totolink",
            "В веб-панели найдите сведения о VPN-клиенте. Если есть только "
            "VPN passthrough или обычные протоколы, напрямую наш профиль "
            "не подключается. У бюджетных моделей может не хватать памяти "
            "для современного ядра.",
        ),
    ),
    "guide_netgear": (
        "NETGEAR / Linksys",
        vendor_guide(
            "NETGEAR / Linksys",
            "Раздел VPN Service часто предназначен для доступа к домашней "
            "сети извне, а не для подключения к внешнему VPN. Проверьте "
            "наличие именно VLESS + REALITY-клиента. Поддержку альтернативной "
            "прошивки проверяйте отдельно для каждой ревизии.",
        ),
    ),
    "guide_unifi": (
        "Ubiquiti / UniFi",
        vendor_guide(
            "Ubiquiti / UniFi / EdgeRouter",
            "В UniFi Network проверьте Settings / VPN / VPN Client. "
            "Штатные OpenVPN/WireGuard-клиенты не совместимы с нашим ключом. "
            "EdgeRouter и UniFi имеют разные прошивки. Не устанавливайте "
            "неподдерживаемые пакеты на основной шлюз.",
            openwrt=False,
            docs="https://help.ui.com/hc/en-us/articles/16357883221015-"
                 "UniFi-Gateway-WireGuard-VPN-Client",
        ),
    ),
    "guide_firewall": (
        "pfSense / OPNsense",
        vendor_guide(
            "pfSense / OPNsense / другие сетевые шлюзы",
            "В разделе VPN проверьте поддерживаемые клиентские протоколы. "
            "Не импортируйте VLESS в WireGuard/OpenVPN/IPsec. Для продвинутой "
            "сети можно использовать отдельный Linux/OpenWrt-шлюз с Xray "
            "и отдельным сегментом; изменение политик маршрутизации основного "
            "firewall требует знания вашей схемы сети.",
            openwrt=False,
            docs="https://docs.netgate.com/pfsense/en/latest/vpn/selection.html",
        ),
    ),
    "guide_isp": (
        "Роутер провайдера / Mesh",
        vendor_guide(
            "Роутер провайдера / GPON / Mesh / 4G/5G",
            "Проверьте ограничения провайдера. Не меняйте WAN, VLAN, GPON, "
            "PPPoE, IPTV и телефонные настройки без согласования. "
            "На закрытом устройстве оставьте основное подключение как есть. "
            "Для Mesh проверяйте головной узел, а не каждый ретранслятор.",
            openwrt=False,
        ),
    ),
    "guide_immortalwrt": (
        "ImmortalWrt / OpenWrt-форки",
        "ImmortalWrt / OpenWrt-форки\n\n"
        "1. Проверьте точную сборку прошивки, архитектуру и менеджер пакетов "
        "(opkg или apk), сделайте резервную копию.\n"
        "2. Используйте совместимые пакеты PassWall2 и Xray только для своей "
        "сборки; не смешивайте репозитории разных версий.\n"
        "3. В PassWall2 импортируйте VLESS-профиль или введите параметры. "
        "Убедитесь, что доступны REALITY и Vision. Настройте правила для одного "
        "устройства, проверьте работу и только затем расширяйте охват.\n"
        "4. При сбое выключите клиент, восстановите прежние настройки.\n"
        "Документация: " + PASSWALL + CHECK,
    ),
    "guide_gateway": (
        "Отдельный VPN-роутер",
        "Универсальный вариант для несовместимого роутера\n\n"
        "1. Подберите отдельный роутер, совместимый с OpenWrt/PassWall2 "
        "или Keenetic/XKeen, по точной модели и ревизии.\n"
        "2. " + GATEWAY + "\n"
        "3. В разделе «Моя подписка» скопируйте личный VLESS-ключ. "
        "Настройте VPN на дополнительном роутере по соответствующей инструкции.\n"
        "4. Проверьте внешний IP, DNS, IPv6, перезапуск и возврат к основной "
        "сети. При обновлении ключа обновите профиль на дополнительном роутере. "
        "Не открывайте его панель управления или прокси-порты в интернет."
        + CHECK,
    ),
})

ROUTER_GUIDES = (
    "guide_openwrt", "guide_keenetic", "guide_tplink", "guide_asus",
    "guide_xiaomi", "guide_mikrotik", "guide_glinet", "guide_huawei",
    "guide_dlink", "guide_tenda", "guide_netgear", "guide_unifi",
    "guide_firewall", "guide_isp", "guide_immortalwrt", "guide_gateway",
    "guide_other_router",
)
GUIDE_ROUTE_PATTERN = "|".join(key.removeprefix("guide_") for key in GUIDES)
DEVICE_GUIDE_ROWS = (
    ("guide_ios", "guide_android"),
    ("guide_windows", "guide_macos"),
    ("guide_linux", "guide_tv"),
    ("guide_router",),
)
DEVICE_GUIDES = tuple(key for row in DEVICE_GUIDE_ROWS for key in row)
