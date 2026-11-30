package panel.i18n

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.nio.charset.StandardCharsets

enum class AppLanguage(val code: String, val displayName: String, val preferredFont: String) {
    ZH("zh", "中文", "Microsoft YaHei UI"),
    EN("en", "English", "Segoe UI"),
    JA("ja", "日本語", "Yu Gothic UI"),
    ;

    companion object {
        fun fromCode(code: String?): AppLanguage =
            entries.firstOrNull { it.code.equals(code?.trim(), ignoreCase = true) } ?: ZH
    }
}

class I18nRegistry(private val packs: Map<AppLanguage, Map<String, String>>) {
    fun text(lang: AppLanguage, key: String, vararg args: Pair<String, Any>): String {
        val raw = packs[lang]?.get(key)
            ?: packs[AppLanguage.ZH]?.get(key)
            ?: key
        var out = raw
        for ((k, v) in args) {
            out = out.replace("{$k}", v.toString())
        }
        return out
    }

    fun keysFor(lang: AppLanguage): Set<String> = packs[lang]?.keys ?: emptySet()

    companion object {
        fun loadFromResources(): I18nRegistry {
            val map = AppLanguage.entries.associateWith { lang ->
                val stream = I18nRegistry::class.java.getResourceAsStream("/i18n/${lang.code}.json")
                    ?: error("Missing i18n resource /i18n/${lang.code}.json")
                val content = stream.readAllBytes().toString(StandardCharsets.UTF_8)
                val obj = Json.parseToJsonElement(content).jsonObject
                obj.mapValues { it.value.jsonPrimitive.content }
            }
            return I18nRegistry(map)
        }
    }
}
