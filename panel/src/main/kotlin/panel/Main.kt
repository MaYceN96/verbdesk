package panel

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Window
import androidx.compose.ui.window.application
import androidx.compose.ui.window.rememberWindowState
import panel.audit.PanelAuditWriter
import panel.config.PanelConfigManager
import panel.gateway.GatewayClient
import panel.i18n.AppLanguage
import panel.i18n.I18nRegistry
import panel.proxy.SingBoxManager
import panel.services.DefaultWindowsRuntimeAdapter
import panel.services.ServiceManager
import panel.skin.SkinLoadResult
import panel.skin.SkinManager
import panel.sysops.SystemActionExecutor
import panel.ui.DashboardView
import panel.ui.LoginView
import panel.ui.PanelTheme
import panel.ui.WizardView
import java.net.URI
import java.net.http.HttpClient
import java.net.http.HttpRequest
import java.net.http.HttpResponse
import java.nio.file.Path
import java.time.Duration

fun main() = application {
    val i18n = remember { I18nRegistry.loadFromResources() }
    val localApp = System.getenv("LOCALAPPDATA") ?: "."
    val skinsDir = Path.of(localApp, "desktop-verbs-panel", "skins")
    val skinManager = remember { SkinManager(skinsDir) }
    val configManager = remember { PanelConfigManager() }
    val singBox = remember {
        val sb = SingBoxManager()
        val savedBin = configManager.current().singBoxPath.trim()
        if (savedBin.isNotEmpty()) {
            sb.singBoxBinaryPath = Path.of(savedBin)
        }
        sb
    }
    val auditWriter = remember { PanelAuditWriter() }
    val healthHttp = remember { HttpClient.newBuilder().connectTimeout(Duration.ofMillis(800)).build() }
    val runtimeAdapter = remember {
        DefaultWindowsRuntimeAdapter(
            gatewayHealthFn = {
                runCatching {
                    val req = HttpRequest.newBuilder(URI.create("http://127.0.0.1:56202/health"))
                        .timeout(Duration.ofMillis(800))
                        .GET()
                        .build()
                    val resp = healthHttp.send(req, HttpResponse.BodyHandlers.discarding())
                    resp.statusCode() == 200 || resp.statusCode() == 401
                }.getOrDefault(false)
            },
        )
    }
    val serviceManager = remember {
        ServiceManager(
            runtime = runtimeAdapter,
            singBoxManager = singBox,
            commandLaunchProvider = { id -> configManager.resolveServiceLaunch(id, singBox) },
        )
    }
    val sysOps = remember {
        SystemActionExecutor(
            auditWriter = auditWriter,
            serviceManager = serviceManager,
            singBoxManager = singBox,
            dvKeysScriptPathProvider = { configManager.resolveDvKeysPath() },
            pythonExecutableProvider = { configManager.resolvePythonExecutable() },
            workDirProvider = {
                configManager.current().projectDir.trim()
                    .takeIf { it.isNotEmpty() }
                    ?.let { Path.of(it).toAbsolutePath() }
            },
        )
    }
    val gateway = remember { GatewayClient("127.0.0.1:56202") }

    val initialCfg = remember { configManager.current() }
    var language by remember {
        mutableStateOf(
            AppLanguage.entries.firstOrNull { it.code.equals(initialCfg.language, ignoreCase = true) } ?: AppLanguage.ZH,
        )
    }
    var skin by remember { mutableStateOf(skinManager.defaultSkin) }
    var wizardDone by remember {
        mutableStateOf(initialCfg.wizardCompleted && configManager.validateProjectDir(initialCfg.projectDir).ok)
    }
    var unlocked by remember { mutableStateOf(false) }
    val enableSetScopes = remember { System.getenv("DV_PANEL_ENABLE_SET_SCOPES") != "0" }

    val t: (String, Array<out Pair<String, Any>>) -> String = { key, args -> i18n.text(language, key, *args) }

    Window(
        onCloseRequest = {
            // M6：退出即弃掉内存凭据；M28：关面板不关托管服务
            gateway.clearSession()
            exitApplication()
        },
        title = t("app.title", emptyArray()),
        state = rememberWindowState(width = 1100.dp, height = 740.dp),
    ) {
        PanelTheme(skin = skin, language = language) {
            when {
                !wizardDone -> WizardView(
                    skin = skin,
                    language = language,
                    t = t,
                    gateway = gateway,
                    sysOps = sysOps,
                    singBox = singBox,
                    serviceManager = serviceManager,
                    configManager = configManager,
                    onLanguageChange = {
                        language = it
                        configManager.update { cfg -> cfg.copy(language = it.code) }
                    },
                    onWizardCompleted = {
                        configManager.update { cfg -> cfg.copy(wizardCompleted = true, language = language.code) }
                        wizardDone = true
                        unlocked = gateway.isUnlocked()
                    },
                )
                !unlocked -> LoginView(
                    skin = skin,
                    t = t,
                    gateway = gateway,
                    onUnlocked = { unlocked = true },
                )
                else -> DashboardView(
                    skin = skin,
                    language = language,
                    availableSkins = skinManager.listAvailableIds(),
                    setScopesEnabled = enableSetScopes, // M23：三方联调确认通过，默认开放（可用 DV_PANEL_ENABLE_SET_SCOPES=0 关闭）
                    t = t,
                    gateway = gateway,
                    serviceManager = serviceManager,
                    singBox = singBox,
                    sysOps = sysOps,
                    configManager = configManager,
                    onSelectSkin = { id ->
                        when (val res = skinManager.loadSkin(id)) {
                            is SkinLoadResult.Ok -> {
                                skin = res.skin
                                null
                            }
                            is SkinLoadResult.Rejected -> {
                                skin = res.fallback
                                res.reason
                            }
                        }
                    },
                    onSelectLanguage = {
                        language = it
                        configManager.update { cfg -> cfg.copy(language = it.code) }
                    },
                    onLocked = { unlocked = false },
                )
            }
        }
    }
}
