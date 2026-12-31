import java.util.Base64

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val releaseVersionName = providers.gradleProperty("releaseVersionName").orNull
val releaseVersionCode = providers.gradleProperty("releaseVersionCode").orNull?.let { value ->
    value.toIntOrNull() ?: error("releaseVersionCode must be an integer, got: $value")
}
val releaseStoreFile = providers.gradleProperty("releaseStoreFile").orNull
val releaseStorePassword = providers.gradleProperty("releaseStorePassword").orNull
val releaseKeyAlias = providers.gradleProperty("releaseKeyAlias").orNull
val releaseKeyPassword = providers.gradleProperty("releaseKeyPassword").orNull
val hasReleaseSigning = listOf(
    releaseStoreFile,
    releaseStorePassword,
    releaseKeyAlias,
    releaseKeyPassword,
).all { !it.isNullOrBlank() }

val personalBuild = providers.environmentVariable("BSS_PRIVATE_BUILD").orNull == "1"
val pairingDir = rootProject.file("server/.cluster")
val aiUrl = if (personalBuild) pairingDir.resolve("mobile.url").readText().trim() else ""
val backupFile = if (personalBuild) pairingDir.resolve("mobile-backup.url") else null
val edgeDir = backupFile?.parentFile
val edgeUrl = edgeDir?.resolve("mobile-edge.url")?.takeIf { it.isFile }?.readText()?.trim().orEmpty()
val backupUrl = backupFile?.takeIf { it.isFile }?.readText()?.trim().orEmpty()
val edgePublic = if (edgeUrl.isEmpty()) "" else requireNotNull(edgeDir).resolve("edge.pub").readText().trim()
if (edgeUrl.isNotEmpty()) {
    require(edgePublic.matches(Regex("[A-Za-z0-9+/=]{500,720}")))
    require(edgeUrl != aiUrl && edgeUrl != backupUrl && edgeUrl.matches(Regex("https://[a-zA-Z0-9.-]+(:[0-9]+)?")))
}
if (backupUrl.isNotEmpty()) {
    require(backupUrl != aiUrl && backupUrl.matches(Regex("https://[a-zA-Z0-9.-]+(:[0-9]+)?")))
}

val aiInvite = if (personalBuild) pairingDir.resolve("enroll.token").readText().trim() else ""
val aiCa = if (personalBuild) Base64.getEncoder().encodeToString(pairingDir.resolve("ca.crt").readBytes()) else ""
if (personalBuild) {
    require(aiUrl.matches(Regex("https://[a-zA-Z0-9.-]+(:[0-9]+)?")))
    require(aiInvite.matches(Regex("[a-f0-9]{64}")))
}

android {
    buildFeatures { buildConfig = true }
    namespace = "com.retrsoft.bilisponsorskip"
    compileSdk = 35

    sourceSets {
        getByName("main").res.srcDir("../assets/android-res")
    }

    defaultConfig {
        applicationId = "com.retrsoft.bilisponsorskip"
        buildConfigField("String", "AI_EDGE_PUBLIC", "\"$edgePublic\"")
        buildConfigField("String", "AI_EDGE_URL", "\"$edgeUrl\"")
        buildConfigField("String", "AI_BACKUP_URL", "\"$backupUrl\"")
        buildConfigField("String", "AI_URL", "\"$aiUrl\"")
        buildConfigField("String", "AI_INVITE", "\"$aiInvite\"")
        buildConfigField("String", "AI_CA", "\"$aiCa\"")
        minSdk = 24
        targetSdk = 35
        versionCode = releaseVersionCode ?: 6
        versionName = releaseVersionName ?: "0.2.4"
    }

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = file(requireNotNull(releaseStoreFile))
                storePassword = requireNotNull(releaseStorePassword)
                keyAlias = requireNotNull(releaseKeyAlias)
                keyPassword = requireNotNull(releaseKeyPassword)
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            if (hasReleaseSigning) signingConfig = signingConfigs.getByName("release")
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_11
        targetCompatibility = JavaVersion.VERSION_11
    }

    kotlinOptions {
        jvmTarget = "11"
    }

    packaging {
        // LSPosed loads module native libraries directly from base.apk. They
        // therefore need to stay uncompressed and page-aligned for the linker.
        jniLibs.useLegacyPackaging = false
        resources.excludes += setOf(
            "META-INF/AL2.0",
            "META-INF/LGPL2.1",
            "META-INF/LICENSE*",
            "META-INF/NOTICE*",
        )
    }

    lint {
        checkReleaseBuilds = false
    }

    dependenciesInfo {
        includeInApk = false
        includeInBundle = false
    }
}

dependencies {
    compileOnly("de.robv.android.xposed:api:82")
    implementation("org.luckypray:dexkit:2.2.0")
    implementation("com.google.android.material:material:1.8.0")
    implementation("androidx.preference:preference:1.2.1")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.robolectric:robolectric:4.14.1")
    testImplementation("org.json:json:20250517")
}
