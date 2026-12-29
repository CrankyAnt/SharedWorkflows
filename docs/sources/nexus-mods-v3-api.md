# Nexus Mods API v3 upload reference

- **Sources:**
  - <https://api.nexusmods.com/openapi.yaml> (OpenAPI 3.0.3, `info.version: 3.0.0`)
  - Official Nexus Mods upload clients:
    - [Nexus-Mods/Vortex `uploadHeaders.ts`](https://github.com/Nexus-Mods/Vortex/blob/4836d298db21ac27debe39e954b94065edc16c00/packages/nexus-api-v3/src/uploadHeaders.ts) and [`transport.ts`](https://github.com/Nexus-Mods/Vortex/blob/4836d298db21ac27debe39e954b94065edc16c00/src/main/src/uploading/transport.ts)
    - [Nexus-Mods/upload-action `src/index.ts`](https://github.com/Nexus-Mods/upload-action/blob/63b8e77630af2d367f4c5bb27a5f5f926485d427/src/index.ts)
    - [Nexus-Mods/NexusModsAuthorToolsUE `NexusModsApiClient.cpp`](https://github.com/Nexus-Mods/NexusModsAuthorToolsUE/blob/25852a4f5b000660dff7169770e9a60c963f3a38/Source/NexusModsAuthorTools/Private/Services/NexusModsApiClient.cpp)
- **Retrieved:** 2026-12-29

## Base URL and authentication

- Base URL: `https://api.nexusmods.com/v3`
- Authentication header: `apikey: <personal API key>` on Nexus Mods API requests.
- Presigned storage URLs authenticate through their signed query string and do not take `apikey`.

## Endpoints used by `nexus-release`

### `POST /uploads` (Stable; `md5` required from 2026-12-01)

- Use for files up to 100 MiB (`104,857,600` bytes).
- Request JSON: `{"size_bytes": <int64>, "filename": "<name>", "md5": "<32-char hex>"}`.
- Response `201`: `{"data": {"id": "<uuid>", "user": {"id": "..."}, "state": "created", "presigned_url": "<url>"}}`.
- Upload bytes with `PUT <presigned_url>` and headers:
  - `Content-Type: application/octet-stream`
  - `Content-Length: <size_bytes>`
  - `Content-MD5: <base64 of raw 16-byte MD5 digest>`
  - `Content-Disposition: attachment; filename="<filename>"`
- The OpenAPI specification omits `Content-Type` and `Content-Length` from `POST /uploads`. Nexus Mods storage signs `content-type` (`application/octet-stream`) alongside `content-disposition`, `content-md5` and `host` (matching `uploadHeadersFor` in `Nexus-Mods/Vortex`), and rejects requests that omit `Content-Type` or send another media type with HTTP `403 SignatureDoesNotMatch`.

### `POST /uploads/multipart` (Stable)

- Use for files larger than 100 MiB.
- Request JSON: `{"size_bytes": <int64>, "filename": "<name>"}`.
- Response `201`: `{"data": {"id": "<uuid>", "user": {"id": "..."}, "state": "created", "part_size_bytes": <int64>, "part_presigned_urls": ["<url>", ...], "complete_presigned_url": "<url>"}}`.
- Upload each slice of `part_size_bytes` bytes with `PUT <part_presigned_url>`, `Content-Type: application/octet-stream` and `Content-Length: <part_length>`, and read the `ETag` response header.
- Complete with `POST <complete_presigned_url>`, `Content-Type: application/xml`, `Content-Length: <body_length>`, and body:
  `<CompleteMultipartUpload><Part><PartNumber>1</PartNumber><ETag>...</ETag></Part></CompleteMultipartUpload>`.
- The OpenAPI specification omits `Content-Type` and `Content-Length` for both part `PUT` requests and the completion `POST`. All three official Nexus Mods upload clients (`Vortex`, `upload-action` and `NexusModsAuthorToolsUE`) send `Content-Type: application/octet-stream` and `Content-Length` on part `PUT` requests and `Content-Type: application/xml` on the completion `POST`.

### `POST /uploads/{id}/finalise` and `GET /uploads/{id}` (Stable)

- `POST /uploads/{id}/finalise` closes the upload session (`200`, `{"data": {"id", "user", "state"}}`). The OpenAPI specification defines no request body or headers; `nexus-release` sends `Content-Length: 0` without a `Content-Type` header.
- `GET /uploads/{id}` polls until `data.state` is `"available"` (only states `"created"` and `"available"` exist).

### `GET /mod-files/{id}/versions` (Experimental)

- Response `200`: `{"data": {"versions": [{"id", "version", ...}]}}`.
- Used before upload to check whether the derived version already exists for `file-id`.

### `POST /mod-files/{id}/versions` (Experimental)

- Request JSON:
  - Required: `upload_id` (UUID), `name` (1..50 chars, `^[a-zA-Z0-9 _'().-]+$`), `version` (1..50 chars, `^[a-zA-Z0-9.-]+$`), `file_category` (`"main" | "optional" | "miscellaneous"`).
  - Optional: `description` (max 255 chars), `archive_existing_file` (bool, default `false`), `update_mod_version` (bool, default `false`).
- Response `201`: `{"data": {"file": {"id", "game_scoped_id", "name", "file_category"}, "version": {"id", "position"}}}`.
- No delete endpoint exists for mod file versions.

### `GET /mods/{id}/changelogs` and `POST /mods/{id}/changelogs` (Experimental)

- `GET /mods/{id}/changelogs?page=<1..>&page_size=<1..100>` (`id` pattern `^[0-9]+$`).
  - Response `200`: `{"data": [{"version": "...", "entries": ["..."]}], "meta": {"page": <int>, "page_size": <int>, "total_count": <int>}}`.
- `POST /mods/{id}/changelogs`:
  - Request JSON: `{"version": "<1..50 chars>", "changelog": "<1..65535 chars>"}`.
  - Response `201`: `{"data": {"version": "...", "changelog": "..."}}`.
  - Additive-only; repeating adds duplicate entries and no delete endpoint exists.
  - The specification states no format for `changelog`. A public changelog read through `GET /mods/{id}/changelogs` on 2026-12-25 held Markdown characters as text, and none of its 126 entries held a line break: Nexus Mods stores each line that is not empty as an entry.
