package panel.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Checkbox
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonPrimitive
import panel.config.PanelConfigManager
import panel.gateway.ActionOutcome
import panel.gateway.ConsoleStateResponse
import panel.gateway.GatewayClient
import panel.gateway.StateOutcome
import panel.i18n.AppLanguage
import panel.proxy.ProxyNode
import panel.proxy.SingBoxManager
import panel.services.ManagedServiceId
import panel.services.ProbeHealth
import panel.services.ServiceManager
import panel.services.ServiceProbeSnapshot
import panel.skin.SkinSpec
import panel.sysops.SysOpResult
import panel.sysops.SystemActionExecutor
import java.nio.file.Files
import java.nio.file.Path
import javax.swing.JFileChooser

enum class PanelTab(val i18nKey: String) {
    OVERVIEW("nav.overview"),
    PROXY("nav.proxy"),
    SSH("nav.ssh"),
    KEYS_READONLY("nav.keys_readonly"),
    KEYS_MANAGE("nav.keys_manage"),
    SETTINGS("nav.settings"),
}

@Composable
fun DashboardView(
    skin: SkinSpec,
    language: AppLanguage,
    availableSkins: List<String>,
    setScopesEnabled: Boolean,
    t: (String, Array<out Pair<String, Any>>) -> String,
    gateway: GatewayClient,
    serviceManager: ServiceManager,
    singBox: SingBoxManager,
    sysOps: SystemActionExecutor,
    configManager: PanelConfigManager,
    onSelectSkin: (String) -> String?,
    onSelectLanguage: (AppLanguage) -> Unit,
    onLocked: () -> Unit,
) {
    var activeTab by remember { mutableStateOf(PanelTab.OVERVIEW) }
    var state by remember { mutableStateOf<ConsoleStateResponse?>(null) }
    var probes by remember { mutableStateOf<List<ServiceProbeSnapshot>>(emptyList()) }
    var feedback by remember { mutableStateOf<String?>(null) }

    fun refreshAll() {
        probes = serviceManager.probeAll()
        when (val res = gateway.fetchState()) {
            is StateOutcome.Success -> state = res.state
            is StateOutcome.Unauthorized -> onLocked()
            is StateOutcome.Error -> feedback = res.message
        }
    }

    LaunchedEffect(Unit) {
        while (true) {
            refreshAll()
            delay(5000)
        }
    }

    Row(modifier = Modifier.fillMaxSize().background(skin.backgroundColor()).padding(16.dp), horizontalArrangement = Arrangement.spacedBy(16.dp)) {
        // 左侧导航栏
        Surface(
            modifier = Modifier.width(220.dp).fillMaxHeight(),
            shape = RoundedCornerShape(skin.cornerRadiusDp.dp),
            color = skin.surfaceColor(),
        ) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(t("app.title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.titleMedium)
                PanelTab.entries.forEach { tab ->
                    val selected = tab == activeTab
                    OutlinedButton(
                        onClick = { activeTab = tab },
                        modifier = Modifier.fillMaxWidth(),
                        colors = ButtonDefaults.outlinedButtonColors(
                            containerColor = if (selected) skin.accentColor() else skin.surfaceColor(),
                            contentColor = if (selected) skin.backgroundColor() else skin.textColor(),
                        ),
                    ) {
                        Text(t(tab.i18nKey, emptyArray()))
                    }
                }
                androidx.compose.foundation.layout.Spacer(Modifier.weight(1f))
                OutlinedButton(onClick = { refreshAll() }, modifier = Modifier.fillMaxWidth()) {
                    Text(t("app.refresh", emptyArray()))
                }
                Button(
                    onClick = {
                        gateway.logout()
                        onLocked()
                    },
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(t("app.logout", emptyArray()))
                }
            }
        }

        // 右侧内容区
        Column(
            modifier = Modifier.weight(1f).fillMaxHeight().verticalScroll(rememberScrollState()),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            if (feedback != null) {
                Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor()) {
                    Text(feedback!!, modifier = Modifier.padding(12.dp), color = skin.accentColor())
                }
            }

            when (activeTab) {
                PanelTab.OVERVIEW -> OverviewAndServicesSection(
                    skin = skin,
                    t = t,
                    state = state,
                    probes = probes,
                    sysOps = sysOps,
                    serviceManager = serviceManager,
                    onFeedback = { feedback = it },
                ) { refreshAll() }
                PanelTab.PROXY -> ProxySection(
                    skin = skin,
                    t = t,
                    singBox = singBox,
                    sysOps = sysOps,
                    configManager = configManager,
                    tunnelProbe = probes.firstOrNull { it.id == ManagedServiceId.TUNNEL },
                    onFeedback = { feedback = it },
                    onChanged = { refreshAll() },
                )
                PanelTab.SSH -> SshSection(skin, t, sysOps) { feedback = it }
                PanelTab.KEYS_READONLY -> KeysReadOnlySection(skin, t, state)
                PanelTab.KEYS_MANAGE -> KeysManageSection(skin, t, state, gateway, setScopesEnabled) { msg ->
                    feedback = msg
                    refreshAll()
                }
                PanelTab.SETTINGS -> SettingsSection(skin, language, availableSkins, configManager, t, onSelectSkin, onSelectLanguage) { feedback = it }
            }
        }
    }
}

@Composable
private fun OverviewAndServicesSection(
    skin: SkinSpec,
    t: (String, Array<out Pair<String, Any>>) -> String,
    state: ConsoleStateResponse?,
    probes: List<ServiceProbeSnapshot>,
    sysOps: SystemActionExecutor,
    serviceManager: ServiceManager,
    onFeedback: (String) -> Unit,
    onChanged: () -> Unit,
) {
    Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor(), modifier = Modifier.fillMaxWidth()) {
        Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                Text(t("services.title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.titleMedium)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Button(onClick = {
                        val results = serviceManager.startAllOrdered()
                        val errors = results.mapNotNull { (id, res) ->
                            res.exceptionOrNull()?.let { "${id.id}: ${it.message}" }
                        }
                        if (errors.isNotEmpty()) {
                            onFeedback(errors.joinToString(" | "))
                        } else {
                            onFeedback(t("services.start_all_ok", emptyArray()))
                        }
                        onChanged()
                    }) { Text(t("services.start_all", emptyArray())) }
                    OutlinedButton(onClick = {
                        val results = serviceManager.stopAllReverse()
                        val errors = results.mapNotNull { (id, res) ->
                            res.exceptionOrNull()?.let { "${id.id}: ${it.message}" }
                        }
                        if (errors.isNotEmpty()) {
                            onFeedback(errors.joinToString(" | "))
                        } else {
                            onFeedback(t("services.stop_all_ok", emptyArray()))
                        }
                        onChanged()
                    }) { Text(t("services.stop_all", emptyArray())) }
                }
            }
            probes.forEach { snap ->
                val svcTitle = when (snap.id) {
                    ManagedServiceId.SSHD -> t("services.sshd", emptyArray())
                    ManagedServiceId.MUX -> t("services.mux", emptyArray())
                    ManagedServiceId.RELAY -> t("services.relay", emptyArray())
                    ManagedServiceId.GATEWAY -> t("services.gateway", emptyArray())
                    ManagedServiceId.TUNNEL -> t("services.tunnel", emptyArray())
                }
                val baseStatusText = when (snap.overall) {
                    ProbeHealth.GREEN -> t("status.green", emptyArray())
                    ProbeHealth.YELLOW_TRANSIENT -> t("status.yellow_transient", emptyArray())
                    ProbeHealth.GRAY_IDLE -> t("status.gray_idle", emptyArray())
                    ProbeHealth.RED -> t("status.red", emptyArray())
                    ProbeHealth.STOPPED -> t("status.stopped", emptyArray())
                    ProbeHealth.DEAD_INSTANCE -> t("status.dead_instance", emptyArray())
                }
                val detailSuffix = when (snap.detail) {
                    "egress_up_reverse_down" -> " (${t("probe.tunnel_split", emptyArray())})"
                    "node_pool_empty" -> " (${t("probe.tunnel_empty", emptyArray())})"
                    else -> ""
                }
                val statusText = "$baseStatusText$detailSuffix"
                Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                    Column {
                        Text("$svcTitle — $statusText")
                        val details = buildList {
                            snap.portListening?.let { add("${t("probe.port_listening", emptyArray())}=$it") }
                            snap.processAlive?.let { add("${t("probe.process_alive", emptyArray())}=$it") }
                            snap.managedInstanceAlive?.let { add("${t("probe.managed_instance", emptyArray())}=$it") }
                            snap.serviceState?.let { add("${t("probe.service_state", emptyArray())}=$it") }
                            snap.healthEndpointOk?.let { add("${t("probe.health_endpoint", emptyArray())}=$it") }
                            snap.muxSessionCount?.let { add("${t("probe.mux_sessions", emptyArray())}=$it") }
                            snap.tunnelNodeName?.let { add("${t("probe.tunnel_egress", emptyArray())}=$it") }
                            snap.reverseSshAlive?.let { add("${t("probe.tunnel_reverse", emptyArray())}=$it") }
                        }.joinToString(" | ")
                        if (details.isNotEmpty()) Text(details, color = skin.inactiveColor())
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        OutlinedButton(onClick = {
                            val r = if (snap.id == ManagedServiceId.SSHD) {
                                sysOps.executeServiceAction("service_start", "sshd")
                            } else {
                                sysOps.executeProcessAction("process_start", snap.id.id)
                            }
                            when (r) {
                                is SysOpResult.Success -> onFeedback(r.message)
                                is SysOpResult.Rejected -> onFeedback(r.message)
                            }
                            onChanged()
                        }) { Text(t("services.start", emptyArray())) }
                        OutlinedButton(onClick = {
                            val r = if (snap.id == ManagedServiceId.SSHD) {
                                sysOps.executeServiceAction("service_stop", "sshd")
                            } else {
                                sysOps.executeProcessAction("process_stop", snap.id.id)
                            }
                            when (r) {
                                is SysOpResult.Success -> onFeedback(r.message)
                                is SysOpResult.Rejected -> onFeedback(r.message)
                            }
                            onChanged()
                        }) { Text(t("services.stop", emptyArray())) }
                    }
                }
            }
            // M21：提权通道单独报告，弹框占用期间不报故障
            val elevLabel = when {
                state?.elevationDialogBusy == true -> t("probe.elevation_busy", emptyArray())
                state?.brokerOk == true -> t("status.green", emptyArray())
                else -> t("status.red", emptyArray())
            }
            Text("${t("probe.elevation_channel", emptyArray())}: $elevLabel", color = if (state?.brokerOk == true || state?.elevationDialogBusy == true) skin.activeColor() else skin.accentColor())
        }
    }
}

@Composable
private fun ProxySection(
    skin: SkinSpec,
    t: (String, Array<out Pair<String, Any>>) -> String,
    singBox: SingBoxManager,
    sysOps: SystemActionExecutor,
    configManager: PanelConfigManager,
    tunnelProbe: ServiceProbeSnapshot?,
    onFeedback: (String) -> Unit,
    onChanged: () -> Unit,
) {
    var cfg by remember { mutableStateOf(singBox.readCurrentConfig()) }
    var singBoxPathInput by remember {
        mutableStateOf(
            configManager.current().singBoxPath.ifBlank { singBox.singBoxBinaryPath.toString() },
        )
    }
    var addMode by remember { mutableStateOf("paste") }
    var importPath by remember { mutableStateOf("") }
    var pasteLinks by remember { mutableStateOf("") }
    var manualTag by remember { mutableStateOf("node-1") }
    var manualProto by remember { mutableStateOf("shadowsocks") }
    var manualServer by remember { mutableStateOf("") }
    var manualPort by remember { mutableStateOf("443") }
    var manualMethod by remember { mutableStateOf("aes-256-gcm") }
    var manualCred by remember { mutableStateOf("") }

    fun reloadCfg() {
        cfg = singBox.readCurrentConfig()
        onChanged()
    }

    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        // 1. sing-box 可执行文件与启停控制
        Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor(), modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text(t("proxy.title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.titleMedium)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                    OutlinedTextField(
                        value = singBoxPathInput,
                        onValueChange = { singBoxPathInput = it },
                        label = { Text(t("proxy.singbox_path", emptyArray())) },
                        singleLine = true,
                        modifier = Modifier.weight(1f),
                    )
                    OutlinedButton(onClick = {
                        val chooser = JFileChooser().apply {
                            fileSelectionMode = JFileChooser.FILES_ONLY
                            dialogTitle = t("proxy.singbox_path", emptyArray())
                        }
                        if (chooser.showOpenDialog(null) == JFileChooser.APPROVE_OPTION) {
                            singBoxPathInput = chooser.selectedFile.absolutePath
                        }
                    }) { Text(t("settings.browse", emptyArray())) }
                    Button(onClick = {
                        val trimmed = singBoxPathInput.trim()
                        if (trimmed.isEmpty() || !Files.isRegularFile(Path.of(trimmed))) {
                            onFeedback(t("proxy.singbox_missing", arrayOf("path" to trimmed)))
                            return@Button
                        }
                        singBox.singBoxBinaryPath = Path.of(trimmed)
                        configManager.update { it.copy(singBoxPath = trimmed) }.fold(
                            onSuccess = { onFeedback(t("proxy.singbox_saved", emptyArray())) },
                            onFailure = { onFeedback(it.message ?: "Save failed") },
                        )
                    }) { Text(t("proxy.save_path", emptyArray())) }
                }

                val singBoxProcStatus = when {
                    tunnelProbe?.processAlive == true -> t("proxy.proc_running", emptyArray())
                    tunnelProbe?.overall == ProbeHealth.DEAD_INSTANCE -> t("status.dead_instance", emptyArray())
                    else -> t("status.stopped", emptyArray())
                }
                val reverseSshStatus = if (tunnelProbe?.reverseSshAlive == true) {
                    t("status.green", emptyArray())
                } else {
                    t("proxy.reverse_disconnected", emptyArray())
                }
                Row(horizontalArrangement = Arrangement.spacedBy(10.dp), verticalAlignment = Alignment.CenterVertically) {
                    Column {
                        Text("${t("proxy.singbox_proc", emptyArray())}: $singBoxProcStatus")
                        Text("${t("probe.tunnel_reverse", emptyArray())}: $reverseSshStatus", color = skin.inactiveColor())
                    }
                    Button(onClick = {
                        when (val r = sysOps.executeProcessAction("process_start", "sing-box")) {
                            is SysOpResult.Success -> onFeedback(r.message)
                            is SysOpResult.Rejected -> onFeedback(r.message)
                        }
                        onChanged()
                    }) { Text(t("services.start", emptyArray())) }
                    OutlinedButton(onClick = {
                        when (val r = sysOps.executeProcessAction("process_stop", "sing-box")) {
                            is SysOpResult.Success -> onFeedback(r.message)
                            is SysOpResult.Rejected -> onFeedback(r.message)
                        }
                        onChanged()
                    }) { Text(t("services.stop", emptyArray())) }
                }
            }
        }

        // 2. 节点列表（切换 + 删除）
        Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor(), modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                val activeCfg = cfg
                if (activeCfg == null || activeCfg.nodes.isEmpty()) {
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                        SealDecoration(skin)
                        Text(t("probe.tunnel_empty", emptyArray()), color = skin.inactiveColor())
                    }
                } else {
                    Text("${t("proxy.current_node", emptyArray())}: ${activeCfg.selectedNode} (127.0.0.1:${activeCfg.listenPort})")
                    activeCfg.nodes.forEach { node ->
                        val isCurrent = node.tag == activeCfg.selectedNode
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            OutlinedButton(
                                onClick = {
                                    when (val r = sysOps.switchProxyNode(node.tag)) {
                                        is SysOpResult.Success -> {
                                            onFeedback(r.message)
                                            reloadCfg()
                                        }
                                        is SysOpResult.Rejected -> onFeedback(r.message)
                                    }
                                },
                                modifier = Modifier.weight(1f),
                                colors = ButtonDefaults.outlinedButtonColors(
                                    containerColor = if (isCurrent) skin.accentColor() else skin.surfaceColor(),
                                    contentColor = if (isCurrent) skin.backgroundColor() else skin.textColor(),
                                ),
                            ) {
                                Text("${node.tag} (${node.protocol} ${node.server}:${node.port})")
                            }
                            OutlinedButton(onClick = {
                                singBox.removeNode(node.tag).fold(
                                    onSuccess = {
                                        onFeedback(t("proxy.node_removed", arrayOf("tag" to node.tag)))
                                        reloadCfg()
                                    },
                                    onFailure = { onFeedback(it.message ?: "Remove failed") },
                                )
                            }) { Text(t("proxy.remove_node", emptyArray())) }
                        }
                    }
                }
            }
        }

        // 3. 添加 / 导入节点配置 + 格式说明
        Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor(), modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text(t("proxy.add_title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.titleMedium)
                Text(t("proxy.format_hint", emptyArray()), color = skin.inactiveColor())
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    listOf(
                        "paste" to t("wizard.proxy_paste", emptyArray()),
                        "import" to t("wizard.proxy_import", emptyArray()),
                        "manual" to t("wizard.proxy_manual", emptyArray()),
                    ).forEach { (id, label) ->
                        OutlinedButton(
                            onClick = { addMode = id },
                            colors = ButtonDefaults.outlinedButtonColors(
                                containerColor = if (addMode == id) skin.accentColor() else skin.surfaceColor(),
                                contentColor = if (addMode == id) skin.backgroundColor() else skin.textColor(),
                            ),
                        ) { Text(label) }
                    }
                }
                when (addMode) {
                    "import" -> Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                        OutlinedTextField(
                            value = importPath,
                            onValueChange = { importPath = it },
                            label = { Text(t("wizard.proxy_import_path", emptyArray())) },
                            singleLine = true,
                            modifier = Modifier.weight(1f),
                        )
                        OutlinedButton(onClick = {
                            val chooser = JFileChooser().apply {
                                fileSelectionMode = JFileChooser.FILES_ONLY
                                dialogTitle = t("wizard.proxy_import_path", emptyArray())
                            }
                            if (chooser.showOpenDialog(null) == JFileChooser.APPROVE_OPTION) {
                                importPath = chooser.selectedFile.absolutePath
                            }
                        }) { Text(t("settings.browse", emptyArray())) }
                    }
                    "paste" -> OutlinedTextField(
                        value = pasteLinks,
                        onValueChange = { pasteLinks = it },
                        label = { Text(t("wizard.proxy_paste_label", emptyArray())) },
                        placeholder = { Text("ss://... / trojan://... / vless://...") },
                        modifier = Modifier.fillMaxWidth(),
                    )
                    else -> {
                        OutlinedTextField(value = manualTag, onValueChange = { manualTag = it }, label = { Text(t("wizard.proxy_tag", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                        OutlinedTextField(value = manualProto, onValueChange = { manualProto = it }, label = { Text(t("wizard.proxy_protocol", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                        OutlinedTextField(value = manualServer, onValueChange = { manualServer = it }, label = { Text(t("wizard.proxy_server", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                        OutlinedTextField(value = manualPort, onValueChange = { manualPort = it }, label = { Text(t("wizard.proxy_port", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                        OutlinedTextField(value = manualMethod, onValueChange = { manualMethod = it }, label = { Text(t("proxy.method_label", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                        OutlinedTextField(value = manualCred, onValueChange = { manualCred = it }, label = { Text(t("wizard.proxy_credential", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                    }
                }
                Button(onClick = {
                    val parsed = when (addMode) {
                        "import" -> singBox.importFromExistingConfig(Path.of(importPath.trim()))
                        "paste" -> singBox.parseShareLinks(pasteLinks)
                        else -> singBox.fromManualNode(
                            ProxyNode(
                                tag = manualTag,
                                protocol = manualProto,
                                server = manualServer,
                                port = manualPort.toIntOrNull() ?: 0,
                                credential = manualCred,
                                method = manualMethod.trim(),
                            ),
                        )
                    }
                    parsed.fold(
                        onSuccess = { incoming ->
                            singBox.mergeNodes(incoming).fold(
                                onSuccess = {
                                    onFeedback(t("proxy.node_added", arrayOf("count" to incoming.nodes.size)))
                                    reloadCfg()
                                },
                                onFailure = { onFeedback(it.message ?: "Save failed") },
                            )
                        },
                        onFailure = { onFeedback(it.message ?: "Parse failed") },
                    )
                }) { Text(t("proxy.add_apply", emptyArray())) }
            }
        }
    }
}

@Composable
private fun SshSection(
    skin: SkinSpec,
    t: (String, Array<out Pair<String, Any>>) -> String,
    sysOps: SystemActionExecutor,
    onFeedback: (String) -> Unit,
) {
    var pubKey by remember { mutableStateOf("") }
    var comment by remember { mutableStateOf("") }
    var keys by remember { mutableStateOf(sysOps.listSshKeys()) }

    Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor(), modifier = Modifier.fillMaxWidth()) {
        Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(t("ssh.title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.titleMedium)
            Text(t("ssh.target_file", emptyArray()), color = skin.inactiveColor())
            OutlinedTextField(value = pubKey, onValueChange = { pubKey = it }, label = { Text(t("ssh.pubkey_placeholder", emptyArray())) }, modifier = Modifier.fillMaxWidth())
            OutlinedTextField(value = comment, onValueChange = { comment = it }, label = { Text(t("ssh.comment_placeholder", emptyArray())) }, modifier = Modifier.fillMaxWidth())
            Button(onClick = {
                when (val r = sysOps.addSshKey(pubKey, comment)) {
                    is SysOpResult.Success -> {
                        pubKey = ""
                        comment = ""
                        keys = sysOps.listSshKeys()
                        onFeedback(r.message)
                    }
                    is SysOpResult.Rejected -> onFeedback(r.message)
                }
            }) { Text(t("ssh.add_key", emptyArray())) }
            if (keys.isEmpty()) {
                SealDecoration(skin)
            } else {
                keys.forEach { k ->
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Text("${k.comment.ifEmpty { k.keyType }} | ${k.fingerprintSha256}")
                        OutlinedButton(onClick = {
                            when (val r = sysOps.removeSshKey(k.fingerprintSha256)) {
                                is SysOpResult.Success -> {
                                    keys = sysOps.listSshKeys()
                                    onFeedback(r.message)
                                }
                                is SysOpResult.Rejected -> onFeedback(r.message)
                            }
                        }) { Text(t("ssh.remove_key", emptyArray())) }
                    }
                }
            }
        }
    }
}

@Composable
private fun KeysReadOnlySection(
    skin: SkinSpec,
    t: (String, Array<out Pair<String, Any>>) -> String,
    state: ConsoleStateResponse?,
) {
    val allScopes = listOf("gui", "shell", "shell:elevated", "admin")
    Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor(), modifier = Modifier.fillMaxWidth()) {
        Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(t("keys.readonly_title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.titleMedium)
            val entries = state?.keys.orEmpty()
            if (entries.isEmpty()) {
                SealDecoration(skin)
            } else {
                entries.forEach { k ->
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Column {
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                Text("${k.caller} (${k.id})")
                                if (k.fullAccess) Text(t("keys.badge_full_access", emptyArray()), color = skin.activeColor())
                                when (k.isManager) {
                                    true -> Text(t("keys.badge_manager", emptyArray()), color = skin.activeColor())
                                    null -> Text(t("keys.no_roster_info", emptyArray()), color = skin.inactiveColor())
                                    false -> Unit
                                }
                            }
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                allScopes.forEach { sc ->
                                    val held = sc in k.scopes
                                    Text(sc, color = if (held) skin.accentColor() else skin.inactiveColor())
                                }
                            }
                        }
                        Text(k.derivedStatus, color = skin.inactiveColor())
                    }
                }
            }
        }
    }
}

@Composable
private fun KeysManageSection(
    skin: SkinSpec,
    t: (String, Array<out Pair<String, Any>>) -> String,
    state: ConsoleStateResponse?,
    gateway: GatewayClient,
    setScopesEnabled: Boolean,
    onActionDone: (String) -> Unit,
) {
    var callerInput by remember { mutableStateOf("") }
    var scopesInput by remember { mutableStateOf("gui") }
    var noteInput by remember { mutableStateOf("") }
    // 明文只在内存态短期展示，关闭或离开页面即清空
    var activePlaintext by remember { mutableStateOf<Pair<String, String>?>(null) }
    var copiedHint by remember { mutableStateOf(false) }
    // 行内改权限编辑态：editingKeyId 与当前勾选的 scopes
    var editingKeyId by remember { mutableStateOf<String?>(null) }
    var editingScopes by remember { mutableStateOf<Set<String>>(emptySet()) }
    val clipboardManager = LocalClipboardManager.current
    val editableScopeOrder = listOf("gui", "shell", "shell:elevated")

    DisposableEffect(Unit) {
        onDispose {
            activePlaintext = null
        }
    }

    fun handleKeyOpOutcome(res: ActionOutcome) {
        when (res) {
            is ActionOutcome.Receipt -> {
                if (res.plaintext != null) {
                    activePlaintext = (res.keyId.orEmpty()) to res.plaintext
                    copiedHint = false
                }
                val msg = if (res.status == "unknown") {
                    t("keys.unknown_hint", emptyArray())
                } else {
                    "${res.status} (${res.errorCode ?: "ok"})"
                }
                onActionDone(msg)
            }
            is ActionOutcome.Rejected -> onActionDone(res.message)
            is ActionOutcome.Unauthorized -> onActionDone(t("login.failed", emptyArray()))
        }
    }

    Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor(), modifier = Modifier.fillMaxWidth()) {
        Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(t("keys.manage_title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.titleMedium)

            if (activePlaintext != null) {
                val (kid, pt) = activePlaintext!!
                Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.backgroundColor(), modifier = Modifier.fillMaxWidth()) {
                    Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        Text("${t("keys.plaintext_title", emptyArray())} ($kid)", color = skin.accentColor())
                        Text(pt, color = skin.textColor())
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                            Button(onClick = {
                                clipboardManager.setText(AnnotatedString(pt))
                                copiedHint = true
                            }) { Text(t("keys.plaintext_copy", emptyArray())) }
                            OutlinedButton(onClick = {
                                activePlaintext = null
                                copiedHint = false
                            }) { Text(t("keys.plaintext_dismiss", emptyArray())) }
                            if (copiedHint) Text(t("keys.plaintext_copied", emptyArray()), color = skin.activeColor())
                        }
                    }
                }
            }

            OutlinedTextField(value = callerInput, onValueChange = { callerInput = it }, label = { Text(t("keys.caller_label", emptyArray())) }, modifier = Modifier.fillMaxWidth())
            OutlinedTextField(value = scopesInput, onValueChange = { scopesInput = it }, label = { Text(t("keys.scopes_label", emptyArray())) }, modifier = Modifier.fillMaxWidth())
            OutlinedTextField(value = noteInput, onValueChange = { noteInput = it }, label = { Text(t("keys.note_label", emptyArray())) }, modifier = Modifier.fillMaxWidth())
            Button(
                onClick = {
                    val tc = callerInput.trim()
                    if (tc.isEmpty()) {
                        onActionDone(t("keys.caller_required", emptyArray()))
                        return@Button
                    }
                    val scArr = JsonArray(scopesInput.split(",").map { it.trim() }.filter { it.isNotEmpty() }.map { JsonPrimitive(it) })
                    val res = gateway.invokeAction(
                        "keys_create",
                        mapOf(
                            "target_caller" to JsonPrimitive(tc),
                            "scopes" to scArr,
                            "note" to JsonPrimitive(noteInput.trim()),
                        ),
                    )
                    handleKeyOpOutcome(res)
                },
                enabled = callerInput.isNotBlank(),
            ) { Text(t("keys.create", emptyArray())) }

            if (!setScopesEnabled) {
                Text(t("keys.set_scopes_disabled_reason", emptyArray()), color = skin.inactiveColor())
            }

            state?.keys?.filter { it.derivedStatus != "revoked" }?.forEach { k ->
                Column(modifier = Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Text("${k.caller} (${k.id}) [${k.scopes.joinToString(",")}]")
                        Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                            OutlinedButton(onClick = {
                                val res = gateway.invokeAction("keys_revoke", mapOf("key_id" to JsonPrimitive(k.id)))
                                handleKeyOpOutcome(res)
                            }) { Text(t("keys.revoke", emptyArray())) }
                            OutlinedButton(onClick = {
                                val scArr = JsonArray(k.scopes.map { JsonPrimitive(it) })
                                val res = gateway.invokeAction("keys_rotate", mapOf("target_caller" to JsonPrimitive(k.caller), "scopes" to scArr))
                                handleKeyOpOutcome(res)
                            }) { Text(t("keys.rotate", emptyArray())) }
                            OutlinedButton(
                                onClick = {
                                    if (editingKeyId == k.id) {
                                        editingKeyId = null
                                    } else {
                                        editingKeyId = k.id
                                        editingScopes = k.scopes.filter { it in editableScopeOrder }.toSet()
                                    }
                                },
                                enabled = setScopesEnabled,
                            ) { Text(t("keys.set_scopes", emptyArray())) }
                        }
                    }

                    if (setScopesEnabled && editingKeyId == k.id) {
                        Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.backgroundColor(), modifier = Modifier.fillMaxWidth()) {
                            Row(
                                modifier = Modifier.padding(10.dp).fillMaxWidth(),
                                horizontalArrangement = Arrangement.spacedBy(12.dp),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                editableScopeOrder.forEach { sc ->
                                    val checked = sc in editingScopes
                                    Row(verticalAlignment = Alignment.CenterVertically) {
                                        Checkbox(
                                            checked = checked,
                                            onCheckedChange = { isChecked ->
                                                editingScopes = if (isChecked) editingScopes + sc else editingScopes - sc
                                            },
                                        )
                                        Text(sc)
                                    }
                                }
                                Button(
                                    onClick = {
                                        val nextOrdered = editableScopeOrder.filter { it in editingScopes }
                                        val nextScopes = JsonArray(nextOrdered.map { JsonPrimitive(it) })
                                        val expScopes = JsonArray(k.scopes.map { JsonPrimitive(it) })
                                        val res = gateway.invokeAction(
                                            "keys_set_scopes",
                                            mapOf(
                                                "key_id" to JsonPrimitive(k.id),
                                                "scopes" to nextScopes,
                                                "expected_scopes" to expScopes,
                                            ),
                                        )
                                        editingKeyId = null
                                        handleKeyOpOutcome(res)
                                    },
                                    enabled = editingScopes.isNotEmpty(),
                                ) { Text(t("keys.edit_scopes_apply", emptyArray())) }
                                OutlinedButton(onClick = { editingKeyId = null }) { Text(t("app.cancel", emptyArray())) }
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun SettingsSection(
    skin: SkinSpec,
    language: AppLanguage,
    availableSkins: List<String>,
    configManager: PanelConfigManager,
    t: (String, Array<out Pair<String, Any>>) -> String,
    onSelectSkin: (String) -> String?,
    onSelectLanguage: (AppLanguage) -> Unit,
    onFeedback: (String) -> Unit,
) {
    val currentCfg = remember { configManager.current() }
    var projectDirInput by remember { mutableStateOf(currentCfg.projectDir) }
    var pythonPathInput by remember { mutableStateOf(currentCfg.pythonPath) }

    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor(), modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text(t("settings.paths_title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.titleMedium)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                    OutlinedTextField(
                        value = projectDirInput,
                        onValueChange = { projectDirInput = it },
                        label = { Text(t("settings.project_dir", emptyArray())) },
                        placeholder = { Text(t("settings.project_dir_placeholder", emptyArray())) },
                        singleLine = true,
                        modifier = Modifier.weight(1f),
                    )
                    OutlinedButton(onClick = {
                        val chooser = JFileChooser().apply {
                            fileSelectionMode = JFileChooser.DIRECTORIES_ONLY
                            dialogTitle = t("settings.project_dir", emptyArray())
                        }
                        if (chooser.showOpenDialog(null) == JFileChooser.APPROVE_OPTION) {
                            projectDirInput = chooser.selectedFile.absolutePath
                        }
                    }) { Text(t("settings.browse", emptyArray())) }
                }
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                    OutlinedTextField(
                        value = pythonPathInput,
                        onValueChange = { pythonPathInput = it },
                        label = { Text(t("settings.python_path", emptyArray())) },
                        placeholder = { Text(t("settings.python_path_placeholder", emptyArray())) },
                        singleLine = true,
                        modifier = Modifier.weight(1f),
                    )
                    OutlinedButton(onClick = {
                        val detected = configManager.detectPython()
                        if (detected.resolvedPath.isNotBlank()) {
                            pythonPathInput = detected.resolvedPath
                        }
                        if (detected.ok) {
                            onFeedback(t("settings.python_ok", arrayOf("version" to detected.version)))
                        } else {
                            onFeedback(formatPythonValidationError(detected, t))
                        }
                    }) { Text(t("settings.python_detect", emptyArray())) }
                }
                Button(onClick = {
                    val dirVal = configManager.validateProjectDir(projectDirInput)
                    if (!dirVal.ok) {
                        onFeedback(formatProjectDirValidationError(dirVal, t))
                        return@Button
                    }
                    val pyVal = configManager.validatePython(pythonPathInput)
                    if (!pyVal.ok) {
                        onFeedback(formatPythonValidationError(pyVal, t))
                        return@Button
                    }
                    pythonPathInput = pyVal.resolvedPath
                    configManager.update {
                        it.copy(projectDir = projectDirInput.trim(), pythonPath = pyVal.resolvedPath)
                    }.fold(
                        onSuccess = { onFeedback(t("settings.paths_saved", emptyArray())) },
                        onFailure = { onFeedback(it.message ?: "Save failed") },
                    )
                }) { Text(t("settings.save_paths", emptyArray())) }
            }
        }

        Surface(shape = RoundedCornerShape(skin.cornerRadiusDp.dp), color = skin.surfaceColor(), modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text(t("skin.title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.titleMedium)
                Text(t("skin.select_lang", emptyArray()))
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    AppLanguage.entries.forEach { lang ->
                        OutlinedButton(
                            onClick = { onSelectLanguage(lang) },
                            colors = ButtonDefaults.outlinedButtonColors(
                                containerColor = if (lang == language) skin.accentColor() else skin.surfaceColor(),
                                contentColor = if (lang == language) skin.backgroundColor() else skin.textColor(),
                            ),
                        ) { Text(lang.displayName) }
                    }
                }
                Text(t("skin.select_skin", emptyArray()))
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    availableSkins.forEach { id ->
                        OutlinedButton(
                            onClick = {
                                val err = onSelectSkin(id)
                                if (err != null) onFeedback("${t("skin.invalid_fallback", emptyArray())}: $err")
                            },
                            colors = ButtonDefaults.outlinedButtonColors(
                                containerColor = if (id == skin.id) skin.accentColor() else skin.surfaceColor(),
                                contentColor = if (id == skin.id) skin.backgroundColor() else skin.textColor(),
                            ),
                        ) { Text(id) }
                    }
                }
            }
        }
    }
}
