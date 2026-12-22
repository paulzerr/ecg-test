plugins { id("com.android.application") }
android {
    namespace = "org.ecghome.recorder"
    compileSdk = 36
    defaultConfig {
        applicationId = "org.ecghome.recorder.test"
        minSdk = 31
        targetSdk = 36
        versionCode = 8
        versionName = "0.1.7"
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }
    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }
    sourceSets["main"].assets.srcDir("../../.android-build/assets")
    sourceSets["androidTest"].assets.srcDir("../../.android-build/assets")
    packaging { resources.excludes += setOf("META-INF/DEPENDENCIES", "META-INF/LICENSE*", "META-INF/NOTICE*") }
}
dependencies {
    implementation(files("libs/brainflow-android.aar"))
    testImplementation("junit:junit:4.13.2")
    androidTestImplementation("androidx.test:runner:1.6.2")
    androidTestImplementation("androidx.test.ext:junit:1.2.1")
}
val verifyDebugApk by tasks.registering(Exec::class) {
    dependsOn("packageDebug")
    commandLine("python3", rootProject.file("../brainflow_driver/check_android_package.py"),
        layout.buildDirectory.file("outputs/apk/debug/app-debug.apk").get().asFile)
}
tasks.matching { it.name == "assembleDebug" }.configureEach { finalizedBy(verifyDebugApk) }
