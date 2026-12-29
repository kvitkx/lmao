// Alpine state of the whole page, joined from the slices in frontend/slices/.
// Registered on 'alpine:init'; this module is loaded before Alpine itself (see templates/base.html).

import { registerMd } from "./directives.ts";
import { editsSlice } from "./slices/edits.ts";
import { exportSlice } from "./slices/export.ts";
import { providersSlice } from "./slices/providers.ts";
import { remoteSlice } from "./slices/remote.ts";
import { resultsSlice } from "./slices/results.ts";
import { runSlice } from "./slices/run.ts";
import { settingsSlice } from "./slices/settings.ts";
import { setupSlice } from "./slices/setup.ts";
import { shellSlice } from "./slices/shell.ts";
import { sidebar } from "./sidebar.ts";
import { mix } from "./slices/shared.ts";
import { themeToggle } from "./theme.ts";

document.addEventListener("alpine:init", () => {
    registerMd();
    Alpine.data("sidebar", sidebar);
    Alpine.data("themeToggle", themeToggle);
    Alpine.data("lmao", () =>
        mix(
            shellSlice(),
            setupSlice(),
            settingsSlice(),
            providersSlice(),
            remoteSlice(),
            runSlice(),
            resultsSlice(),
            editsSlice(),
            exportSlice(),
        ),
    );
});
