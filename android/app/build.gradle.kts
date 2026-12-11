plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

android {
    namespace = "ai.welovegoogle.cctv"
    compileSdk = 35
    defaultConfig {
        applicationId = "ai.welovegoogle.cctv"
        minSdk = 26
        targetSdk = 35
        versionCode = (System.getenv("APP_VERSION_CODE") ?: "1").toInt()
        versionName = System.getenv("APP_VERSION_NAME") ?: "1.0.0"
        // the bridge version inside this app (shown in the app and to the portal page)
        val bridgeVersion = Regex("__version__ = \"([^\"]+)\"")
            .find(rootProject.file("../cctvbridge/__init__.py").readText())?.groupValues?.get(1) ?: "?"
        buildConfigField("String", "BRIDGE_VERSION", "\"$bridgeVersion\"")
        // portal address; change for another installation
        buildConfigField("String", "PORTAL_URL", "\"${System.getenv("PORTAL_URL") ?: "https://cctv-agent.welovegoogle.ai"}\"")
        // phones (arm64) + the emulator; the bridge's Python packages and FFmpeg exist for these
        ndk { abiFilters += listOf("arm64-v8a", "x86_64") }
    }
    // One fixed signing key for every build (CI keeps it in its cache; CCTV_KEYSTORE overrides the path), so a new
    // APK installs over the old one. Gradle's own debug key is used only when that file does not exist (local builds).
    val sharedKey = file(System.getenv("CCTV_KEYSTORE") ?: "${System.getProperty("user.home")}/.android/debug.keystore")
    signingConfigs {
        create("shared") {
            storeFile = sharedKey
            storePassword = "android"
            keyAlias = "androiddebugkey"
            keyPassword = "android"
        }
    }
    buildTypes {
        getByName("debug") { if (sharedKey.isFile) signingConfig = signingConfigs.getByName("shared") }
    }
    buildFeatures { buildConfig = true }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
    // FFmpeg is a program (libffmpeg.so in jniLibs): it must be unpacked to run it
    packaging { jniLibs { useLegacyPackaging = true } }
}

// The bridge (Python, same code as on a PC) runs inside the app: copy it from the repository at build time.
val syncBridge by tasks.registering(Sync::class) {
    from(rootProject.file("../cctvbridge")) { exclude("**/__pycache__/**") }
    into(layout.buildDirectory.dir("bridge-python/cctvbridge"))
}
tasks.named("preBuild") { dependsOn(syncBridge) }
tasks.matching { it.name.startsWith("merge") && it.name.endsWith("PythonSources") }.configureEach { dependsOn(syncBridge) }

chaquopy {
    defaultConfig {
        version = "3.10"
        pip {
            install("opencv-python-headless==4.5.1.48")
            install("numpy==1.26.2")
            install("requests")
            install("cryptography==42.0.8")
            install("psutil")
        }
    }
    sourceSets {
        getByName("main") { srcDir("build/bridge-python") }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.activity:activity-ktx:1.9.3")
    // JVM unit tests of the update decisions (UpdateRulesTest): the real org.json instead of Android's stub
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
