package panel.config

import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import panel.proxy.SingBoxManager
import panel.services.ManagedServiceId
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path

@Serializable
data class PanelConfig(
    val projectDir: String = "",
    val pythonPath: String = "",
    val singBoxPath: String = "",
    val language: String = "zh",
    val wizardCompleted: Boolean = false,
)

data class ProjectDirValidation(
    val ok: Boolean,
    val missingFiles: List<String> = emptyList(),
    val errorReason: String? = null,
)

data class PythonValidation(
    val ok: Boolean,
    val resolvedPath: String = "",
    val version: String = "",
    val errorReason: String? = null,
)

data class ServiceLaunchSpec(
    val command: List<String>,
    val workDir: Path,
)

class PanelConfigManager(
    val configPath: Path = defaultConfigPath(),
    private val pythonProbeFn: (List<String>) -> PythonProbeOutput? = ::defaultRunPythonProbe,
) {
    private val json = Json { prettyPrint = true; ignoreUnknownKeys = true; encodeDefaults = true }

    @Volatile
    private var cached: PanelConfig = loadFromDisk()

    fun current(): PanelConfig = cached

    fun loadFromDisk(): PanelConfig {
        if (!Files.isRegularFile(configPath)) return PanelConfig()
        return runCatching {
            val raw = Files.readString(configPath, StandardCharsets.UTF_8)
            json.decodeFromString<PanelConfig>(raw)
        }.getOrElse { PanelConfig() }
    }

    fun save(config: PanelConfig): Result<PanelConfig> = runCatching {
        Files.createDirectories(configPath.parent)
        Files.writeString(configPath, json.encodeToString(config), StandardCharsets.UTF_8)
        cached = config
        config
    }

    fun update(transform: (PanelConfig) -> PanelConfig): Result<PanelConfig> =
        save(transform(cached))

    fun validateProjectDir(dirText: String): ProjectDirValidation {
        val trimmed = dirText.trim()
        if (trimmed.isEmpty()) {
            return ProjectDirValidation(ok = false, errorReason = "project_dir_empty")
        }
        val root = runCatching { Path.of(trimmed) }.getOrNull()
            ?: return ProjectDirValidation(ok = false, errorReason = "project_dir_invalid")
        if (!Files.isDirectory(root)) {
            return ProjectDirValidation(ok = false, errorReason = "project_dir_not_found")
        }
        val missing = REQUIRED_PROJECT_FILES.filter { rel ->
            !Files.isRegularFile(root.resolve(rel))
        }
        return if (missing.isEmpty()) {
            ProjectDirValidation(ok = true)
        } else {
            ProjectDirValidation(ok = false, missingFiles = missing, errorReason = "project_dir_missing_files")
        }
    }

    fun detectPython(): PythonValidation {
        val candidates = buildList {
            add(listOf("py", "-3.14"))
            add(listOf("py", "-3.13"))
            add(listOf("py", "-3.12"))
            add(listOf("py", "-3.11"))
            add(listOf("py", "-3"))
            add(listOf("python"))
            findInstalledPythonExecutables().forEach { add(listOf(it)) }
        }
        var bestFallback: PythonValidation? = null
        for (candidate in candidates) {
            val res = validatePythonCommand(candidate)
            if (res.ok) return res
            if (bestFallback == null && res.version.isNotEmpty()) {
                bestFallback = res
            }
        }
        return bestFallback ?: PythonValidation(ok = false, errorReason = "python_not_found")
    }

    fun validatePython(inputPath: String): PythonValidation {
        val trimmed = inputPath.trim()
        if (trimmed.isEmpty()) {
            return detectPython()
        }
        val cmd = if (trimmed.equals("py -3", ignoreCase = true)) {
            listOf("py", "-3")
        } else {
            listOf(trimmed)
        }
        return validatePythonCommand(cmd)
    }

    private fun validatePythonCommand(baseCmd: List<String>): PythonValidation {
        val out = pythonProbeFn(baseCmd)
            ?: return PythonValidation(ok = false, errorReason = "python_not_found")
        val version = out.version.trim()
        val resolved = out.executable.ifBlank { baseCmd.joinToString(" ") }
        val ok = isVersionAtLeast311(version)
        return if (ok) {
            PythonValidation(ok = true, resolvedPath = resolved, version = version)
        } else {
            PythonValidation(
                ok = false,
                resolvedPath = resolved,
                version = version,
                errorReason = "python_version_too_low",
            )
        }
    }

    fun resolveDvKeysPath(): Result<Path> {
        val cfg = cached
        val dirVal = validateProjectDir(cfg.projectDir)
        if (!dirVal.ok) {
            return Result.failure(IllegalStateException(formatProjectDirError(dirVal)))
        }
        val root = Path.of(cfg.projectDir.trim())
        val dvKeys = root.resolve("bin").resolve("dv-keys.py")
        if (!Files.isRegularFile(dvKeys)) {
            return Result.failure(IllegalStateException("Missing required file: ${dvKeys.toAbsolutePath()}"))
        }
        return Result.success(dvKeys.toAbsolutePath())
    }

    fun resolvePythonExecutable(): Result<String> {
        val pyVal = validatePython(cached.pythonPath)
        if (!pyVal.ok) {
            val detail = when (pyVal.errorReason) {
                "python_version_too_low" -> "Python >= 3.11 required, found ${pyVal.version} (${pyVal.resolvedPath})"
                else -> "Python >= 3.11 not found (configured: '${cached.pythonPath}')"
            }
            return Result.failure(IllegalStateException(detail))
        }
        return Result.success(pyVal.resolvedPath)
    }

    fun resolveServiceLaunch(id: ManagedServiceId, singBoxManager: SingBoxManager): Result<ServiceLaunchSpec> {
        val dirVal = validateProjectDir(cached.projectDir)
        if (!dirVal.ok) {
            return Result.failure(IllegalStateException(formatProjectDirError(dirVal)))
        }
        val root = Path.of(cached.projectDir.trim()).toAbsolutePath()

        return when (id) {
            ManagedServiceId.SSHD -> Result.failure(IllegalStateException("sshd is managed as a Windows service"))
            ManagedServiceId.GATEWAY -> {
                val py = resolvePythonExecutable().getOrElse { return Result.failure(it) }
                val entryFile = root.resolve("dv").resolve("entry").resolve("http.py")
                if (!Files.isRegularFile(entryFile)) {
                    return Result.failure(IllegalStateException("Missing required file: $entryFile"))
                }
                val configFile = root.resolve("config.json")
                if (!Files.isRegularFile(configFile)) {
                    val exampleFile = root.resolve("config.example.json")
                    if (Files.isRegularFile(exampleFile)) {
                        Files.copy(exampleFile, configFile)
                    } else {
                        return Result.failure(IllegalStateException("Missing required file: $configFile"))
                    }
                }
                Result.success(
                    ServiceLaunchSpec(
                        command = listOf(py, "-m", "dv.entry.http", "--port", "56202"),
                        workDir = root,
                    ),
                )
            }
            ManagedServiceId.RELAY -> {
                val py = resolvePythonExecutable().getOrElse { return Result.failure(it) }
                val entryFile = root.resolve("dv").resolve("entry").resolve("relay.py")
                if (!Files.isRegularFile(entryFile)) {
                    return Result.failure(IllegalStateException("Missing required file: $entryFile"))
                }
                Result.success(
                    ServiceLaunchSpec(
                        command = listOf(py, "-m", "dv.entry.relay", "--listen"),
                        workDir = root,
                    ),
                )
            }
            ManagedServiceId.MUX -> {
                val pyCandidates = listOf(
                    root.resolve("bin").resolve("mux.py"),
                    root.resolve("tools").resolve("mux.py"),
                )
                val exeCandidates = listOf(
                    root.resolve("bin").resolve("mux.exe"),
                    root.resolve("vendor").resolve("bin").resolve("mux.exe"),
                )
                val foundPy = pyCandidates.firstOrNull { Files.isRegularFile(it) }
                val foundExe = exeCandidates.firstOrNull { Files.isRegularFile(it) }
                when {
                    foundExe != null -> Result.success(
                        ServiceLaunchSpec(command = listOf(foundExe.toString(), "--serve"), workDir = root),
                    )
                    foundPy != null -> {
                        val py = resolvePythonExecutable().getOrElse { return Result.failure(it) }
                        Result.success(
                            ServiceLaunchSpec(command = listOf(py, foundPy.toString(), "--serve"), workDir = root),
                        )
                    }
                    else -> Result.failure(
                        IllegalStateException("Missing mux executable or script in project directory: ${root.resolve("bin").resolve("mux.py")}"),
                    )
                }
            }
            ManagedServiceId.TUNNEL -> {
                val effectiveBin = cached.singBoxPath.trim()
                    .takeIf { it.isNotEmpty() }
                    ?.let { Path.of(it) }
                    ?: singBoxManager.singBoxBinaryPath
                singBoxManager.singBoxBinaryPath = effectiveBin
                singBoxManager.verifyBinaryHash().onFailure { return Result.failure(it) }
                val runtimeCfg = singBoxManager.writeRuntimeConfig().getOrElse { return Result.failure(it) }
                Result.success(
                    ServiceLaunchSpec(
                        command = listOf(effectiveBin.toAbsolutePath().toString(), "run", "-c", runtimeCfg.toAbsolutePath().toString()),
                        workDir = root,
                    ),
                )
            }
        }
    }

    private fun formatProjectDirError(valResult: ProjectDirValidation): String = when (valResult.errorReason) {
        "project_dir_empty" -> "Project directory is not configured"
        "project_dir_not_found" -> "Project directory does not exist"
        "project_dir_missing_files" -> "Missing required files in project directory: ${valResult.missingFiles.joinToString(", ")}"
        else -> "Invalid project directory"
    }

    companion object {
        val REQUIRED_PROJECT_FILES: List<String> = listOf(
            "bin/dv-keys.py",
            "dv/entry/http.py",
            "dv/entry/relay.py",
        )

        fun defaultConfigPath(): Path {
            val localApp = System.getenv("LOCALAPPDATA") ?: "."
            return Path.of(localApp, "desktop-verbs-panel", "panel-config.json")
        }

        fun isVersionAtLeast311(versionText: String): Boolean {
            val parts = versionText.trim().split(".")
            val major = parts.getOrNull(0)?.toIntOrNull() ?: return false
            val minor = parts.getOrNull(1)?.toIntOrNull() ?: return false
            return major > 3 || (major == 3 && minor >= 11)
        }

        fun findInstalledPythonExecutables(): List<String> {
            val found = mutableListOf<String>()
            val appData = System.getenv("APPDATA")
            if (!appData.isNullOrBlank()) {
                val uvDir = Path.of(appData, "uv", "python")
                if (Files.isDirectory(uvDir)) {
                    runCatching {
                        Files.list(uvDir).use { stream ->
                            stream.filter { Files.isDirectory(it) }
                                .sorted(Comparator.reverseOrder())
                                .forEach { sub ->
                                    val exe = sub.resolve("python.exe")
                                    if (Files.isRegularFile(exe)) found.add(exe.toAbsolutePath().toString())
                                }
                        }
                    }
                }
            }
            val localApp = System.getenv("LOCALAPPDATA")
            if (!localApp.isNullOrBlank()) {
                listOf("Python314", "Python313", "Python312", "Python311").forEach { ver ->
                    val exe = Path.of(localApp, "Programs", "Python", ver, "python.exe")
                    if (Files.isRegularFile(exe)) found.add(exe.toAbsolutePath().toString())
                }
            }
            val programFiles = System.getenv("ProgramFiles")
            if (!programFiles.isNullOrBlank()) {
                listOf("Python314", "Python313", "Python312", "Python311").forEach { ver ->
                    val exe = Path.of(programFiles, ver, "python.exe")
                    if (Files.isRegularFile(exe)) found.add(exe.toAbsolutePath().toString())
                }
            }
            return found
        }

        fun defaultRunPythonProbe(baseCmd: List<String>): PythonProbeOutput? {
            val script = "import sys; print(sys.executable); print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')"
            return runCatching {
                val proc = ProcessBuilder(baseCmd + listOf("-c", script))
                    .redirectErrorStream(true)
                    .start()
                val text = proc.inputStream.readAllBytes().toString(StandardCharsets.UTF_8)
                val rc = proc.waitFor()
                if (rc != 0) return null
                val lines = text.lines().map { it.trim() }.filter { it.isNotEmpty() }
                if (lines.size < 2) return null
                PythonProbeOutput(executable = lines[0], version = lines[1])
            }.getOrNull()
        }
    }
}

data class PythonProbeOutput(
    val executable: String,
    val version: String,
)
