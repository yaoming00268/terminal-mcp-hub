---
name: drive-hop-image-viewer
description: View local images and UI screenshots from the user's Windows PC with real multimodal vision via disk staging + Google Drive hop when direct local image reads return raw binary text. Works with both files inside connected folders and external host screenshots (e.g. from sandbox-mcp or %TEMP%) staged via Terminal MCP Hub.
---

# Drive-Hop Image Viewer (落盘中转识图)

Inspect local PNG/JPG/WebP/BMP/GIF screenshots on the user's Windows PC with **real multimodal vision** by staging the image onto disk inside the current connected folder (if needed), uploading it through Google Drive (`client:upload_to_drive`), downloading it into the cloud sandbox (`drive:download_file_content`), and inspecting it with the cloud sandbox `view_file` tool.

## When to Use

- Direct local `client:view_file` on an image returns raw binary bytes (such as `PNG...`) instead of an actual visual image.
- Inspecting GUI screenshots captured by `sandbox-mcp`, PowerShell, or build/test artifacts located anywhere on the host PC (even outside the currently connected folder).
- Running an automated GUI visual-testing loop (capture -> stage -> Drive hop -> inspect -> fix -> re-verify) without asking the user to drag images into chat.

## Steps

1. **Stage to disk inside the current connected folder (落盘中转 — when needed)**:
   - If the target image is **already inside** a folder connected to the current chat (and single-image), you may upload it directly in Step 2.
   - If the image is **outside** the current connected folder (e.g. `%TEMP%\sandbox_mcp\...\shots\shot.png` or another drive), OR if you have **multiple screenshots** to review together:
     - Call `stage_image_for_drive_hop` via **Terminal MCP Hub** (`<current_connected_folder>\.terminal_hub\requests\<id>.json` or MCP tool):
       ```json
       {
         "id": "stage-001",
         "tool": "stage_image_for_drive_hop",
         "arguments": {
           "source_paths": ["C:\\path\\to\\shot1.png", "C:\\path\\to\\shot2.png"],
           "output_name": "visual_check.png",
           "max_width": 1920,
           "cleanup_previous": true
         }
       }
       ```
     - Read `staged_path` (inside `<current_connected_folder>\.terminal_hub\vision\`, automatically gitignored) and `filename` from the response, and verify `mounted_folder_match: true`.
2. **Load Drive tools and upload the local image**:
   - Load `system:drive-find` via `lookup_skills` (unlocks `drive:download_file_content`).
   - Expand `client:upload_to_drive` via `retriever:expand_tools` if not yet declared.
   - Call `client:upload_to_drive` with `FilePath` set to `staged_path` (or the connected local image path) and `FileName` set to a clean ASCII filename (e.g. `visual_check.png`). Record the returned `drive_file_id`.
3. **Download into the cloud sandbox**:
   - Call `drive:download_file_content` with `file_id` set to `drive_file_id` and `local_filename` set to the target filename.
   - Record the exact `local_file_path` returned (typically `<sandbox_workspace>/downloads/<local_filename>`).
4. **Inspect with real multimodal vision**:
   - Call the cloud sandbox `view_file` tool (NOT `client:view_file`) on `local_file_path` — pass `waitForPreviousTools: true` if chained in the same turn.
   - Verify the image is visually rendered, then inspect text, layout, alignment, clipping, contrast, overlapping controls, or anomalies in detail.
5. **Clean up temporary staged images**:
   - After inspection, optionally call `cleanup_staged_images` via Terminal MCP Hub to remove temporary PNGs from `<current_connected_folder>\.terminal_hub\vision\`.

## Gotchas

- **Never** call `client:view_file` on local PNG/JPG/WebP images when it returns raw binary text — it wastes context without providing vision.
- **Never** base64-encode images into chat text to bridge environments; always use disk staging + Google Drive hop.
- **No extra connected folder needed**: `stage_image_for_drive_hop` writes into `<current_connected_folder>\.terminal_hub\vision\`, so `client:upload_to_drive` succeeds without asking the user to connect `%TEMP%` or a separate queue folder.
- Always pass the exact `local_file_path` returned by `drive:download_file_content` to the cloud sandbox `view_file`, and never run `download_file_content` and `view_file` concurrently without `waitForPreviousTools: true`.
- Prefer clean ASCII `FileName` values (e.g. `ui_shot_01.png`) for Drive upload/download reliability.
