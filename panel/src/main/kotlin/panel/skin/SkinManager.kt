package panel.skin

import androidx.compose.ui.graphics.Color
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min
import kotlin.math.pow

data class SkinSpec(
    val id: String,
    val background: String,
    val surface: String,
    val text: String,
    val accent: String,
    val active: String,
    val inactive: String,
    val fontName: String,
    val cornerRadiusDp: Int,
    val decorations: List<String>,
) {
    fun backgroundColor(): Color = parseHexColor(background)
    fun surfaceColor(): Color = parseHexColor(surface)
    fun textColor(): Color = parseHexColor(text)
    fun accentColor(): Color = parseHexColor(accent)
    fun activeColor(): Color = parseHexColor(active)
    fun inactiveColor(): Color = parseHexColor(inactive)
}

sealed class SkinLoadResult {
    data class Ok(val skin: SkinSpec) : SkinLoadResult()
    data class Rejected(val reason: String, val fallback: SkinSpec) : SkinLoadResult()
}

object SkinValidator {
    val ALLOWED_SLOTS: Set<String> = setOf(
        "background",
        "surface",
        "text",
        "accent",
        "active",
        "inactive",
        "fontName",
        "cornerRadiusDp",
        "decorations",
    )

    const val MIN_TEXT_CONTRAST = 4.5
    const val MIN_ACTIVE_INACTIVE_LUMINANCE_DIFF = 0.15
    const val MAX_DECORATIONS = 2

    fun parseAndValidate(id: String, rawJson: String, directoryFiles: List<String> = emptyList()): Result<SkinSpec> {
        // M40：皮肤包不得自带字体文件
        val hasFontAsset = directoryFiles.any {
            val lower = it.lowercase()
            lower.endsWith(".ttf") || lower.endsWith(".otf") || lower.endsWith(".ttc") || lower.endsWith(".woff") || lower.endsWith(".woff2")
        }
        if (hasFontAsset) {
            return Result.failure(IllegalArgumentException("Skin must not bundle font files (M40)"))
        }

        val obj = runCatching { Json.parseToJsonElement(rawJson).jsonObject }
            .getOrElse { return Result.failure(IllegalArgumentException("Invalid skin JSON: ${it.message}")) }

        // M38：严禁出现槽位表之外的键
        val extraKeys = obj.keys - ALLOWED_SLOTS
        if (extraKeys.isNotEmpty()) {
            return Result.failure(IllegalArgumentException("Unknown skin slots: $extraKeys (M38)"))
        }

        val missing = ALLOWED_SLOTS - obj.keys
        if (missing.isNotEmpty()) {
            return Result.failure(IllegalArgumentException("Missing skin slots: $missing"))
        }

        val background = obj["background"]!!.jsonPrimitive.content
        val surface = obj["surface"]!!.jsonPrimitive.content
        val text = obj["text"]!!.jsonPrimitive.content
        val accent = obj["accent"]!!.jsonPrimitive.content
        val active = obj["active"]!!.jsonPrimitive.content
        val inactive = obj["inactive"]!!.jsonPrimitive.content
        val fontName = obj["fontName"]!!.jsonPrimitive.content.trim()
        val corner = obj["cornerRadiusDp"]!!.jsonPrimitive.intOrNull
            ?: return Result.failure(IllegalArgumentException("cornerRadiusDp must be integer"))
        val decorations = obj["decorations"]!!.jsonArray.map { it.jsonPrimitive.content }

        if (fontName.isEmpty()) {
            return Result.failure(IllegalArgumentException("fontName cannot be empty"))
        }
        if (corner !in 0..32) {
            return Result.failure(IllegalArgumentException("cornerRadiusDp out of range 0..32"))
        }
        if (decorations.size > MAX_DECORATIONS) {
            return Result.failure(IllegalArgumentException("At most $MAX_DECORATIONS decorations allowed (M40)"))
        }

        val bgLum = relativeLuminance(background) ?: return Result.failure(IllegalArgumentException("Invalid hex: background"))
        val surfLum = relativeLuminance(surface) ?: return Result.failure(IllegalArgumentException("Invalid hex: surface"))
        val textLum = relativeLuminance(text) ?: return Result.failure(IllegalArgumentException("Invalid hex: text"))
        val activeLum = relativeLuminance(active) ?: return Result.failure(IllegalArgumentException("Invalid hex: active"))
        val inactiveLum = relativeLuminance(inactive) ?: return Result.failure(IllegalArgumentException("Invalid hex: inactive"))
        relativeLuminance(accent) ?: return Result.failure(IllegalArgumentException("Invalid hex: accent"))

        // M41：文字/背景对比度校验
        if (contrastRatio(textLum, bgLum) < MIN_TEXT_CONTRAST || contrastRatio(textLum, surfLum) < MIN_TEXT_CONTRAST) {
            return Result.failure(IllegalArgumentException("Text contrast ratio below $MIN_TEXT_CONTRAST (M41)"))
        }

        // M41：亮与灰语义护栏——不能一样亮
        if (abs(activeLum - inactiveLum) < MIN_ACTIVE_INACTIVE_LUMINANCE_DIFF) {
            return Result.failure(IllegalArgumentException("Active vs inactive luminance difference too small (M41)"))
        }

        return Result.success(
            SkinSpec(
                id = id,
                background = background,
                surface = surface,
                text = text,
                accent = accent,
                active = active,
                inactive = inactive,
                fontName = fontName,
                cornerRadiusDp = corner,
                decorations = decorations,
            ),
        )
    }

    fun contrastRatio(l1: Double, l2: Double): Double {
        val hi = max(l1, l2)
        val lo = min(l1, l2)
        return (hi + 0.05) / (lo + 0.05)
    }

    fun relativeLuminance(hex: String): Double? {
        val rgb = parseHexRgb(hex) ?: return null
        fun channel(v: Int): Double {
            val c = v / 255.0
            return if (c <= 0.03928) c / 12.92 else ((c + 0.055) / 1.055).pow(2.4)
        }
        return 0.2126 * channel(rgb.first) + 0.7152 * channel(rgb.second) + 0.0722 * channel(rgb.third)
    }
}

class SkinManager(private val externalSkinsDir: Path) {
    val defaultSkin: SkinSpec by lazy { loadBuiltinDefault() }

    private fun loadBuiltinDefault(): SkinSpec {
        val raw = SkinManager::class.java.getResourceAsStream("/skins/study.json")!!
            .readAllBytes().toString(StandardCharsets.UTF_8)
        return SkinValidator.parseAndValidate("study", raw).getOrThrow()
    }

    fun listAvailableIds(): List<String> {
        val out = mutableListOf(defaultSkin.id)
        if (Files.isDirectory(externalSkinsDir)) {
            Files.list(externalSkinsDir).use { stream ->
                stream.filter { Files.isRegularFile(it) && it.fileName.toString().endsWith(".json") }
                    .map { it.fileName.toString().removeSuffix(".json") }
                    .sorted()
                    .forEach { if (it !in out) out.add(it) }
            }
        }
        return out
    }

    fun loadSkin(id: String): SkinLoadResult {
        if (id == defaultSkin.id) return SkinLoadResult.Ok(defaultSkin)
        val path = externalSkinsDir.resolve("$id.json")
        if (!Files.isRegularFile(path)) {
            return SkinLoadResult.Rejected("Skin not found: $id", defaultSkin)
        }
        val siblingFiles = if (Files.isDirectory(externalSkinsDir)) {
            Files.list(externalSkinsDir).use { s -> s.map { it.fileName.toString() }.toList() }
        } else {
            emptyList()
        }
        val raw = runCatching { Files.readString(path, StandardCharsets.UTF_8) }
            .getOrElse { return SkinLoadResult.Rejected("Failed to read skin: ${it.message}", defaultSkin) }
        return SkinValidator.parseAndValidate(id, raw, siblingFiles).fold(
            onSuccess = { SkinLoadResult.Ok(it) },
            onFailure = { SkinLoadResult.Rejected(it.message ?: "Invalid skin", defaultSkin) },
        )
    }
}

private fun parseHexRgb(hex: String): Triple<Int, Int, Int>? {
    val clean = hex.trim().removePrefix("#")
    if (clean.length != 6 || clean.any { it !in '0'..'9' && it !in 'a'..'f' && it !in 'A'..'F' }) return null
    val r = clean.substring(0, 2).toInt(16)
    val g = clean.substring(2, 4).toInt(16)
    val b = clean.substring(4, 6).toInt(16)
    return Triple(r, g, b)
}

fun parseHexColor(hex: String): Color {
    val (r, g, b) = parseHexRgb(hex) ?: Triple(0, 0, 0)
    return Color(red = r / 255f, green = g / 255f, blue = b / 255f, alpha = 1f)
}
