VoxCraft — Cookie Policy + consent update
==========================================

Place files as follows:

  cookies.html          →  templates/cookies.html          (NEW)
  partials/consent.html →  templates/partials/consent.html (replace)
  base.html             →  templates/base.html             (replace)
  privacy.html          →  templates/privacy.html          (replace)
  app.py                →  app.py                          (replace, or merge if you have local edits)

Routes added:
  GET /cookies  → cookies.html

Footer: Privacy | Cookies | Cookie settings (if GA4) | Terms | Support

Consent banner uses localStorage key voxcraft_consent_v1.
Private/incognito sessions start empty → banner shows again.
