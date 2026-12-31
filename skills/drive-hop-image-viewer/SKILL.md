---
name: drive-hop-image-viewer
description: View local images and UI screenshots from the user's Windows PC with real multimodal vision via a Google Drive hop when direct local image reads return raw binary text. Use whenever conducting visual UI testing, inspecting local PNG/JPG/WebP screenshots or contact sheets, or when the user wants automated visual inspection without manually dragging images into chat.
---

# Drive-Hop Image Viewer (Optional Skill)

Automatically inspect local image files on the user's connected PC folder using multimodal vision by transferring them through Google Drive into the cloud sandbox and viewing them with the sandbox `view_file` tool.

## When to Use

- Direct local file reads on an image return raw binary bytes (such as `PNG...`) instead of a visual image attachment.
- Running an automated GUI visual-testing loop (screenshot, inspect, edit code, rebuild, re-verify) without asking the user to manually drag images into chat.
- Inspecting local contact sheets, single-page UI captures, diagrams, or rendered assets stored in a connected local folder.

## Steps

1. **Check Drive permission**: Confirm the user has authorized using Google Drive as a temporary transfer hop for local images (if not already granted in the conversation or user request).
2. **Batch with a contact sheet first**: When inspecting many screenshots (for example, 5+ UI states), prefer uploading a single combined contact sheet PNG first to spot layout issues at a glance, then upload only the specific full-resolution screenshots that need closer inspection.
3. **Load Drive tools and upload the local image**:
   - Load `system:drive-find` via `lookup_skills` to unlock `drive:download_file_content`.
   - Expand `client:upload_to_drive` via `retriever:expand_tools` if not yet declared.
   - Call `client:upload_to_drive` with `FilePath` set to the local image path and a clear `FileName` (for example, `visual_inspect_contact_sheet.png`). Record the returned `drive_file_id`.
4. **Download to the cloud sandbox**:
   - Call `drive:download_file_content` with `file_id` set to `drive_file_id` and `local_filename` set to the target filename.
   - Note the exact `local_file_path` returned (typically `<sandbox_workspace>/downloads/<local_filename>`).
5. **Inspect with multimodal vision**:
   - Call the sandbox `view_file` tool (not `client:view_file`) on `local_file_path` with `waitForPreviousTools: true` if chained in the same turn.
   - Verify the response attaches the image visually, then perform detailed visual inspection (layout, alignment, clipping, contrast, overlapping controls, text truncation).
6. **Iterate or clean up**:
   - If fixing UI bugs, rebuild, re-capture, and repeat Steps 3-5 on the updated screenshot to verify the fix visually.
   - Keep uploaded filenames clear and minimal; avoid uploading intermediate scripts or unnecessary raw captures.

## Gotchas

- Never use `client:view_file` on local PNGs if it already returned raw binary text in the current environment, as it bloats context with truncated bytes.
- Never print or retype base64 image data across environments to bridge local and cloud files; always use the Drive hop.
- Always pass the exact `local_file_path` returned by `drive:download_file_content` (under `<sandbox_workspace>/downloads/`) to the sandbox `view_file` tool.
- Do not call `drive:download_file_content` and `view_file` in parallel without `waitForPreviousTools: true`, or `view_file` will fail before the download finishes.
