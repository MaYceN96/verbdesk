package panel.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import panel.config.PanelConfigManager
import panel.gateway.GatewayClient
import panel.gateway.LoginOutcome
import panel.i18n.AppLanguage
import panel.proxy.ProxyNode
import panel.proxy.SingBoxManager
import panel.services.ManagedServiceId
import panel.services.ServiceManager
import panel.skin.SkinSpec
import panel.sysops.SysOpResult
import panel.sysops.SystemActionExecutor
import java.nio.file.Path
import javax.swing.JFileChooser

@Composable
fun LoginView(
    skin: SkinSpec,
    t: (String, Array<out Pair<String, Any>>) -> String,
    gateway: GatewayClient,
    onUnlocked: () -> Unit,
) {
    var password by remember { mutableStateOf("") }
    var errorText by remember { mutableStateOf<String?>(null) }
    var retryAfterS by remember { mutableStateOf(0) }

    LaunchedEffect(retryAfterS) {
        if (retryAfterS > 0) {
            delay(1000)
            retryAfterS -= 1
        }
    }

    Column(
        modifier = Modifier.fillMaxSize().background(skin.backgroundColor()).padding(32.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.Center,
    ) {
        Surface(
            modifier = Modifier.width(440.dp),
            shape = RoundedCornerShape(skin.cornerRadiusDp.dp),
            color = skin.surfaceColor(),
        ) {
            Column(modifier = Modifier.padding(24.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text(t("login.title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.headlineSmall)
                    SealDecoration(skin)
                }
                Text(t("login.subtitle", emptyArray()), color = skin.inactiveColor())
                OutlinedTextField(
                    value = password,
                    onValueChange = { password = it },
                    label = { Text(t("login.password_placeholder", emptyArray())) },
                    visualTransformation = PasswordVisualTransformation(),
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                if (retryAfterS > 0) {
                    Text(t("login.locked", arrayOf("seconds" to retryAfterS)), color = skin.accentColor())
                } else if (errorText != null) {
                    Text(errorText!!, color = skin.accentColor())
                }
                Button(
                    onClick = {
                        if (retryAfterS > 0) return@Button
                        when (val res = gateway.login(password)) {
                            is LoginOutcome.Success -> {
                                password = ""
                                errorText = null
                                onUnlocked()
                            }
                            is LoginOutcome.Denied -> {
                                password = ""
                                if (res.retryAfterS != null && res.retryAfterS > 0) {
                                    retryAfterS = res.retryAfterS
                                    errorText = null
                                } else {
                                    errorText = t("login.failed", emptyArray())
                                }
                            }
                            is LoginOutcome.Error -> {
                                errorText = res.message
                            }
                        }
                    },
                    enabled = retryAfterS == 0 && password.isNotEmpty(),
                    colors = ButtonDefaults.buttonColors(containerColor = skin.accentColor(), contentColor = skin.backgroundColor()),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(t("login.submit", emptyArray()))
                }
            }
        }
    }
}

@Composable
fun WizardView(
    skin: SkinSpec,
    language: AppLanguage,
    t: (String, Array<out Pair<String, Any>>) -> String,
    gateway: GatewayClient,
    sysOps: SystemActionExecutor,
    singBox: SingBoxManager,
    serviceManager: ServiceManager,
    configManager: PanelConfigManager,
    onLanguageChange: (AppLanguage) -> Unit,
    onWizardCompleted: () -> Unit,
) {
    var step by remember { mutableStateOf(1) }
    val initCfg = remember { configManager.current() }
    var projectDirInput by remember { mutableStateOf(initCfg.projectDir) }
    var pythonPathInput by remember { mutableStateOf(initCfg.pythonPath) }
    var pythonAutoProbed by remember { mutableStateOf(false) }

    var pwVerified by remember { mutableStateOf(false) }
    var verifyPwInput by remember { mutableStateOf("") }
    var statusMsg by remember { mutableStateOf<String?>(null) }

    var proxyMode by remember { mutableStateOf("import") }
    var importPath by remember { mutableStateOf("") }
    var pasteLinks by remember { mutableStateOf("") }
    var manualProto by remember { mutableStateOf("shadowsocks") }
    var manualServer by remember { mutableStateOf("") }
    var manualPort by remember { mutableStateOf("443") }
    var manualCred by remember { mutableStateOf("") }
    var manualTag by remember { mutableStateOf("node-1") }

    Column(
        modifier = Modifier.fillMaxSize().background(skin.backgroundColor()).padding(32.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.Center,
    ) {
        Surface(
            modifier = Modifier.width(620.dp),
            shape = RoundedCornerShape(skin.cornerRadiusDp.dp),
            color = skin.surfaceColor(),
        ) {
            Column(modifier = Modifier.padding(24.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
                Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                    Text(t("wizard.title", emptyArray()), style = androidx.compose.material3.MaterialTheme.typography.headlineSmall)
                    SealDecoration(skin)
                }

                when (step) {
                    1 -> {
                        Text(t("wizard.step1", emptyArray()))
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            AppLanguage.entries.forEach { lang ->
                                val selected = lang == language
                                OutlinedButton(
                                    onClick = { onLanguageChange(lang) },
                                    colors = ButtonDefaults.outlinedButtonColors(
                                        containerColor = if (selected) skin.accentColor() else skin.surfaceColor(),
                                        contentColor = if (selected) skin.backgroundColor() else skin.textColor(),
                                    ),
                                ) {
                                    Text(lang.displayName)
                                }
                            }
                        }
                        Button(onClick = {
                            statusMsg = null
                            if (!pythonAutoProbed && pythonPathInput.isBlank()) {
                                pythonAutoProbed = true
                                val detected = configManager.detectPython()
                                if (detected.resolvedPath.isNotBlank()) {
                                    pythonPathInput = detected.resolvedPath
                                }
                            }
                            step = 2
                        }) { Text(t("wizard.next", emptyArray())) }
                    }
                    2 -> {
                        Text(t("wizard.step2_paths", emptyArray()))
                        Text(t("wizard.paths_desc", emptyArray()), color = skin.inactiveColor())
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
                            }) {
                                Text(t("settings.browse", emptyArray()))
                            }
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
                                statusMsg = if (detected.ok) {
                                    t("settings.python_ok", arrayOf("version" to detected.version))
                                } else {
                                    formatPythonValidationError(detected, t)
                                }
                            }) {
                                Text(t("settings.python_detect", emptyArray()))
                            }
                        }
                        if (statusMsg != null) Text(statusMsg!!, color = skin.accentColor())
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            OutlinedButton(onClick = { statusMsg = null; step = 1 }) {
                                Text(t("wizard.back", emptyArray()))
                            }
                            Button(onClick = {
                                val dirVal = configManager.validateProjectDir(projectDirInput)
                                if (!dirVal.ok) {
                                    statusMsg = formatProjectDirValidationError(dirVal, t)
                                    return@Button
                                }
                                val pyVal = configManager.validatePython(pythonPathInput)
                                if (!pyVal.ok) {
                                    statusMsg = formatPythonValidationError(pyVal, t)
                                    return@Button
                                }
                                pythonPathInput = pyVal.resolvedPath
                                configManager.update {
                                    it.copy(
                                        projectDir = projectDirInput.trim(),
                                        pythonPath = pyVal.resolvedPath,
                                    )
                                }.onFailure {
                                    statusMsg = it.message
                                    return@Button
                                }
                                statusMsg = null
                                step = 3
                            }) {
                                Text(t("wizard.next", emptyArray()))
                            }
                        }
                    }
                    3 -> {
                        Text(t("wizard.step3_pw", emptyArray()))
                        Text(t("wizard.pw_desc", emptyArray()), color = skin.inactiveColor())
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            Button(
                                onClick = {
                                    when (val r = sysOps.setupConsolePassword()) {
                                        is SysOpResult.Success -> statusMsg = r.message
                                        is SysOpResult.Rejected -> statusMsg = r.message
                                    }
                                },
                            ) {
                                Text(t("wizard.pw_action", emptyArray()))
                            }
                            OutlinedButton(
                                onClick = {
                                    serviceManager.startOne(ManagedServiceId.GATEWAY).fold(
                                        onSuccess = { statusMsg = t("wizard.gateway_started", emptyArray()) },
                                        onFailure = { statusMsg = it.message ?: "Gateway start failed" },
                                    )
                                },
                            ) {
                                Text(t("wizard.start_gateway", emptyArray()))
                            }
                        }
                        OutlinedTextField(
                            value = verifyPwInput,
                            onValueChange = { verifyPwInput = it },
                            label = { Text(t("wizard.pw_verify_placeholder", emptyArray())) },
                            visualTransformation = PasswordVisualTransformation(),
                            singleLine = true,
                            modifier = Modifier.fillMaxWidth(),
                        )
                        if (statusMsg != null) Text(statusMsg!!, color = skin.accentColor())
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            OutlinedButton(onClick = { statusMsg = null; step = 2 }) {
                                Text(t("wizard.back", emptyArray()))
                            }
                            Button(
                                onClick = {
                                    when (val res = gateway.login(verifyPwInput)) {
                                        is LoginOutcome.Success -> {
                                            verifyPwInput = ""
                                            pwVerified = true
                                            statusMsg = null
                                            step = 4
                                        }
                                        is LoginOutcome.Denied -> statusMsg = t("login.failed", emptyArray())
                                        is LoginOutcome.Error -> statusMsg = res.message
                                    }
                                },
                                enabled = verifyPwInput.isNotEmpty(),
                            ) {
                                Text(t("wizard.pw_verify", emptyArray()))
                            }
                        }
                        if (!pwVerified) {
                            Text(t("wizard.pw_required", emptyArray()), color = skin.inactiveColor())
                        }
                    }
                    4 -> {
                        Text(t("wizard.step4_proxy", emptyArray()))
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            listOf(
                                "import" to t("wizard.proxy_import", emptyArray()),
                                "paste" to t("wizard.proxy_paste", emptyArray()),
                                "manual" to t("wizard.proxy_manual", emptyArray()),
                            ).forEach { (id, label) ->
                                OutlinedButton(
                                    onClick = { proxyMode = id },
                                    colors = ButtonDefaults.outlinedButtonColors(
                                        containerColor = if (proxyMode == id) skin.accentColor() else skin.surfaceColor(),
                                        contentColor = if (proxyMode == id) skin.backgroundColor() else skin.textColor(),
                                    ),
                                ) { Text(label) }
                            }
                        }
                        when (proxyMode) {
                            "import" -> OutlinedTextField(
                                value = importPath,
                                onValueChange = { importPath = it },
                                label = { Text(t("wizard.proxy_import_path", emptyArray())) },
                                modifier = Modifier.fillMaxWidth(),
                            )
                            "paste" -> OutlinedTextField(
                                value = pasteLinks,
                                onValueChange = { pasteLinks = it },
                                label = { Text(t("wizard.proxy_paste_label", emptyArray())) },
                                modifier = Modifier.fillMaxWidth().height(100.dp),
                            )
                            else -> {
                                OutlinedTextField(value = manualTag, onValueChange = { manualTag = it }, label = { Text(t("wizard.proxy_tag", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                                OutlinedTextField(value = manualProto, onValueChange = { manualProto = it }, label = { Text(t("wizard.proxy_protocol", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                                OutlinedTextField(value = manualServer, onValueChange = { manualServer = it }, label = { Text(t("wizard.proxy_server", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                                OutlinedTextField(value = manualPort, onValueChange = { manualPort = it }, label = { Text(t("wizard.proxy_port", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                                OutlinedTextField(value = manualCred, onValueChange = { manualCred = it }, label = { Text(t("wizard.proxy_credential", emptyArray())) }, modifier = Modifier.fillMaxWidth())
                            }
                        }
                        if (statusMsg != null) Text(statusMsg!!, color = skin.accentColor())
                        Spacer(Modifier.height(4.dp))
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            Button(
                                onClick = {
                                    val parsed = when (proxyMode) {
                                        "import" -> singBox.importFromExistingConfig(Path.of(importPath.trim()))
                                        "paste" -> singBox.parseShareLinks(pasteLinks)
                                        else -> singBox.fromManualNode(
                                            ProxyNode(
                                                tag = manualTag,
                                                protocol = manualProto,
                                                server = manualServer,
                                                port = manualPort.toIntOrNull() ?: 0,
                                                credential = manualCred,
                                            ),
                                        )
                                    }
                                    parsed.fold(
                                        onSuccess = { cfg ->
                                            singBox.writeNormalizedConfig(cfg).fold(
                                                onSuccess = { onWizardCompleted() },
                                                onFailure = { statusMsg = it.message },
                                            )
                                        },
                                        onFailure = { statusMsg = it.message },
                                    )
                                },
                            ) {
                                Text(t("wizard.finish", emptyArray()))
                            }
                            OutlinedButton(onClick = { onWizardCompleted() }) {
                                Text(t("wizard.proxy_skip", emptyArray()))
                            }
                        }
                    }
                }
            }
        }
    }
}

internal fun formatProjectDirValidationError(
    res: panel.config.ProjectDirValidation,
    t: (String, Array<out Pair<String, Any>>) -> String,
): String = when (res.errorReason) {
    "project_dir_empty" -> t("settings.project_dir_empty", emptyArray())
    "project_dir_not_found" -> t("settings.project_dir_not_found", emptyArray())
    "project_dir_missing_files" -> t(
        "settings.project_dir_missing_files",
        arrayOf("files" to res.missingFiles.joinToString(", ")),
    )
    else -> t("settings.project_dir_invalid", emptyArray())
}

internal fun formatPythonValidationError(
    res: panel.config.PythonValidation,
    t: (String, Array<out Pair<String, Any>>) -> String,
): String = when (res.errorReason) {
    "python_version_too_low" -> t(
        "settings.python_too_low",
        arrayOf("version" to res.version, "path" to res.resolvedPath),
    )
    else -> t("settings.python_not_found", emptyArray())
}
