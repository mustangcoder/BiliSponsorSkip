package de.robv.android.xposed;

// Xposed 在宿主进程提供此类。单元测试只用默认值，不读取模块或宿主的实际配置。
public final class XSharedPreferences {
    public XSharedPreferences(String packageName) {}
    public void reload() {}
    public String getString(String key, String defaultValue) { return defaultValue; }
    public boolean getBoolean(String key, boolean defaultValue) { return defaultValue; }
    public boolean contains(String key) { return false; }
}
