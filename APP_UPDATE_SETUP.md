# LM Analyzer in-app APK updates

This change adds a public update-manifest endpoint and an owner-only publisher.

## Backend setup

1. Apply `sql/lm_app_updates.sql` in the Supabase SQL Editor for project `wlelkwhzhwnezsenvwua`.
2. Ensure Vercel still has the existing `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `OWNER_EMAIL`, and Firebase service-account settings. The Firebase service account is only needed if the publisher's `notify_users` switch is enabled.
3. Deploy the branch after reviewing/merging it. Until the SQL is applied, `/api/app_update` will return a service-unavailable response; no existing app endpoints are changed.

## Publishing an APK

1. Build the Android app with the exact existing package `com.lamanalyzer.app`.
2. Sign it with the same signing certificate as the currently installed app. Do not generate a replacement key. A mismatched signature prevents an in-place update and can require uninstalling the current app, which would erase app data.
3. Increment `versionCode` above every version already distributed.
4. Host the final APK at a public HTTPS URL. The URL must return the actual APK bytes (not an HTML download page).
5. Calculate the exact file size and SHA-256 checksum of that APK.
6. In LM Analyzer > Settings > Publish APK Update, enter version code/name, minimum supported version code, APK HTTPS URL, SHA-256, exact size, release notes, and update/notification choices.
7. The public endpoint is `GET /api/app_update?package_name=com.lamanalyzer.app&version_code=<installedVersionCode>`. The owner-only publisher is `POST /api/app_update`.

## Android integration

The updated `MainActivity.kt` includes:
- automatic update-manifest check on app launch;
- a Settings > Update Center manual check;
- optional or mandatory update prompts;
- HTTPS APK download with strict size and SHA-256 validation;
- package name, version code, and signing-certificate verification before installation;
- Android PackageInstaller handoff.

Add this permission inside the existing manifest's `<manifest>` element, outside `<application>`:

    <uses-permission android:name="android.permission.REQUEST_INSTALL_PACKAGES" />

Do not replace the entire AndroidManifest with a reconstructed baseline. Android 8+ users must allow LM Analyzer to install apps from this source. Android still presents the system installation confirmation; this updater does not silently install APKs.

## Important release safety

- Publishing a release and sending push notifications are separate controls. Push is sent only when the owner enables `Notify all registered devices`.
- Do not publish a release until the APK has been built and tested on a device with the same signing key.
- Do not deploy this backend branch until the SQL migration has been applied.
- The repository currently contains backend code, not the complete Android Studio project or signing keystore. The Android source update is delivered separately; the APK cannot be built or signature continuity proven from the recovered source files alone.
