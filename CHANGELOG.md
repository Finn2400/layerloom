# Changelog

## Unreleased

Tidier window:

- One top row: a switch between Arrange and Paint, Open with the examples beside it, Save, Undo and Redo, and Weave at the right. The layer settings appear there only for models that weave with them.
- The tools over the model take a fraction of the room: only the number fields of the chosen tool are shown, Scale is a tool of its own, and Auto, Fit, Center, Drop and Reset are in the menu More. One menu holds all camera views.
- The parts list shows colors instead of codes, and the palette outlines the color of the selected part. The box "Selected Part", which repeated the list, is gone.
- The status line says what will be printed: size, whether it fits the plate, layer height and filaments.
- Paint has its panel on the same side and the same background as Arrange. The settings of a tool are directly below it, and "Apply paint" appears only while something is selected.
- Weave suggests the layer height that was last chosen for the model.

Fixed:

- Closes every layer when weaving by layers. Layers of parts with a hole came out with open edges, which slicers report as errors, and in rare cases a layer lost a piece of the part.
- Keeps the color of each part inside that part. Where parts touch, the first one no longer colors half a millimeter of its neighbor; where they overlap slightly, the later part wins, as in slicers.
- Cuts out negative parts and leaves out modifiers and support shapes, as slicers do, and says so in a note. Headless weaving used to print them as solid parts.
- Keeps a finished export when the old file is open in another program: it retries, then saves under a new name beside it.
- Stands GLB models upright in Paint, as in Arrange.
- Picks only the part under the pointer. Escape and right-click undo a rotation in progress.
- Shows parts in the 3D preview whatever characters their names contain.
- Follows the display scale of Windows and Linux. At 150%, everything used to be a third too small, and the separate Paint window cut off its buttons.
- Fits small screens: the main window can be 600 instead of 720 pixels high, and its right column scrolls instead of being squeezed.
- Keeps clicks on the model after the window moves to a screen with another display scale.
- Removes the temporary files of an experimental layer-contour weave that had to be stopped by force, as always on Windows.
- Reads plain material colors of GLB files in `layerloom-headless`, and leaves out GLB triangles without an area instead of refusing the file.
- Limits manifold3d to versions below 4, which lack a function that every painted export needs, and skips PyQt5 5.15.12, which crashes as soon as a window opens.
- Writes woven files with exact points; layer heights are no longer rounded to 32 bits.
- Selects a part again when it is clicked in the 3D view, and makes Place work again.
- Place rests the whole model on a flat face of its outer hull. It used to look at the clicked part only and often left the model on an edge.
- Shows part numbers and the mark around the selected part again for every opened 3MF, STL and paint project.
- Brush, Erase and Area select follow fast strokes without gaps, and color exactly the triangle under the pointer.
- "Discard changes" no longer leaves the project marked as changed.
- Shows many more palette colors at once: smaller color tiles in as many columns as fit, and one short button for each filament in the two filter rows.
- Shows the arrows of number fields, the exact paint color on the color button, and no leftover lines in the toolbar or "?" buttons in Windows title bars.

Faster, with less memory:

- Painted export: cutting layers takes a third to a fourteenth of the time, and small exports no longer wait for their search code to be compiled again.
- Weaving by layers: about four times faster, with a sixth to a half of the memory.
- Opening, converting, placing and saving 3MF files: three to eight times faster.
- Importing colored GLB models: two to three times faster in the window and more in `layerloom-headless`. The largest model now depends on the memory of the computer.
- Turning off Rotate, Move and Place on Plate for large files starts at about 30 million triangles.
- Painting: finding the triangle under the pointer takes less than a tenth of a millisecond instead of 8 ms on the Benchy and 116 ms on a model with 1.3 million triangles.

For developers:

- `pytest` runs all test folders, and the CI looks for mistakes with Ruff.
- Older versions of the main window (`3mf_gui_v58.py` to `3mf_gui_v62.py`) can no longer be started on their own; the current one still builds on them.
- Removes the old Tk window and other code that nothing used; `legacy/` keeps the first command-line programs and two older windows.

## 0.6.4a4 - unreleased

- Opens Arrange by default, with the full build plate and pixelated Benchy artwork visible.
- Keeps the selected workspace when loading either tutorial; Paint remains an optional toolbar mode.
- Retains shared model placement, colors, editable projects and geometry export across both modes.
- Checks default startup, tutorial loading in each mode, and export from Arrange in native and frozen GUI tests.
- Simplifies first-run instructions and corrects the security illustration.

This candidate requires new source packages and both Mac installers with their own acceptance record. Earlier candidates remain separate; their test results do not validate these artifacts.

## 0.6.4a3 - unreleased

- Restores the bundled Benchy's CMY colors when a slicer's display names hide the original part recipe tags.
- Resolves equivalent tutorial CMY recipe spellings against the selected palette, so every Benchy part receives its intended recipe.
- Preserves those recipes and imported colors when saving and reopening an editable paint project.
- Adds checks of the actual eight-part Benchy colors and recipe assignments to source tests and the frozen app smoke test.
- Corrects a false overlap report in the validation measurement of final color partitions; material construction and accepted tolerances remain unchanged.
- Records frozen GUI stage timings, responsiveness and progress, with bounded five-minute export waits and a fifteen-minute outer verifier deadline.

This candidate requires new source distributions, both Mac installers and their own validation. The passing 0.6.4a2 baseline does not validate the rebuilt 0.6.4a3 artifacts.

## 0.6.4a2 - unreleased

- Selects the tutorial layer height of 0.16 mm automatically, including after reopening a saved tutorial project.
- Gives the larger Benchy example a 4,096 MiB estimated export budget and shows the active budget in the main export summary; ordinary models retain the 2,048 MiB default.
- Cancels selection-flash timers when a model or window closes, and restores colors correctly after repeated selection.
- Reports unsupported macOS Qt platforms before initializing the native 3D viewer.
- Bundles decorative build-plate artwork so startup no longer searches the user's Downloads folder or requests access to it for that decoration.
- Builds on maintained macOS 15 runners while retaining the ARM macOS 14 target and a required test of each release artifact on macOS 14.
- Updates the Mac first-run and Paint demonstration instructions.

This candidate remains unpublished. Each rebuilt installer needs its own download, Finder, GUI, offline and slicer acceptance evidence.

## 0.6.4a1 - unreleased

- Integrates editable surface painting with the main Paint and Arrange workspace.
- Exports printable filament geometry without per-face paint; editable colors stay in `.llpaint` projects.
- Adds cancellation and an estimated memory budget for geometry conversion.
- Combines the managed desktop/source installer with Paint and packages tutorial models, helper scripts, Paint tests, and workflow documentation.
- Adds installed-wheel Paint conversion checks and native GUI coverage on Linux and Windows.

This is an integration alpha. Release CI, standalone-app validation, and manual first-open checks must pass before distribution.

## 0.6.3 - 2026-06-19

LayerLoom 0.6.3 is a public alpha release focused on the current Qt GUI,
build-plate manipulation, and calibrated CMY palette support.

### Added

- Added the v65 Qt GUI entrypoint through `layerloom-gui`.
- Added whole-model build-plate movement and rotation controls with direct
  viewer interaction.
- Added the optional `Calibrated CMY Normal (core065)` palette.
- Added measured printed-color metadata for calibrated CMY entries, with
  nominal fallback colors for unmeasured recipes.
- Added calibrated Lab/CIEDE2000 matching for imported GLB/3MF source colors
  when the calibrated palette is active.

### Changed

- Kept the default palette workflow unchanged; calibrated CMY is selectable but
  not the default.
- Updated package metadata and documentation for the v65 public entrypoint.

### Notes

- LayerLoom remains alpha research software.
- Calibrated CMY colors are based on the core065 measurement workflow and are
  not a general full-color printer profile.
