# Web frontend integration

What a browser client needs to know to talk to this API: origins and cookies,
tokens, the upload flow, reading files, and the streamed chat. Endpoint
shapes are in Swagger (`/docs`); every JSON response uses the envelope in
[architecture.md](architecture.md#response-envelope).

## Origins and cookies

The refresh token travels as an httpOnly cookie, so the browser must be
allowed to send credentials cross-origin.

- **`CORS_ORIGINS`** must list the web app's origin exactly
  (`http://localhost:5173`, `https://app.example.com`). With the default
  `["*"]` the API turns credentials off, because browsers refuse a wildcard
  origin with cookies, and refresh silently stops working.
- **`credentials: "include"`** on every call to `/auth/verify-otp`,
  `/auth/refresh` and `/auth/logout`. Without it the browser neither stores
  the cookie from verify nor sends it to refresh. Other routes use the
  bearer token and don't need it.
- **`refresh_cookie_samesite`**:
  - `lax` (default) when the web app and API share a registrable domain
    (`app.example.com` + `api.example.com`, or `localhost` on different
    ports). That covers local development.
  - `none` when they're on unrelated domains. It requires HTTPS; the
    cookie is then always `Secure`.
- The cookie is scoped to `Path=/api/v1/auth` and is host-only, so
  JavaScript never sees it and it isn't sent on other API calls.

## Tokens

- Keep the access token (15 min) **in memory**, not `localStorage`, and send
  it as `Authorization: Bearer <token>`.
- On a 401 from any API call, call `POST /auth/refresh` once, then replay
  the request with the new token.
- **Share one refresh between concurrent requests.** If several requests
  get 401 at once, let the first start the refresh and have the rest await
  the same promise. Sending the same cookie twice is a reuse; the server
  tolerates it within `refresh_reuse_grace_seconds` but answers the late
  request with 401.
- If `/auth/refresh` itself returns 401, retry it **once**: another tab may
  have just rotated the cookie, and the browser already holds the new one.
  A second 401 means the session is over; send the user to login.
- On page load there is no access token yet: call `/auth/refresh` to
  restore the session from the cookie.

## Uploading a document

1. `POST /documents` with `title`, `original_filename`, `file_size`
   (bytes) and `file_type` (`application/pdf` or `application/epub+zip`).
   The response's `data` holds `document`, `upload_url`, `upload_method`
   (`PUT`) and `upload_headers`.
2. `PUT` the file to `upload_url` with exactly `upload_headers` and no
   `Authorization` header: the URL is presigned and the headers are part
   of its signature. Use `XMLHttpRequest` if you want an upload progress
   bar (`fetch` has no upload progress events). The URL expires after 15
   minutes.
3. `PATCH /documents/{id}/confirm`. The server checks the stored size and
   queues processing. A 503 means queuing failed; repeat the confirm.
4. Poll `GET /documents/{id}` until `status` is `processed` or `failed`.
   Typical books take seconds to a few minutes.

The bucket needs CORS rules for step 2 to work in a browser; see
[storage.md](storage.md#bucket-cors-required-for-the-web-app).

## Reading a document

`GET /documents/{id}` returns `url`, a presigned GET valid for about 15
minutes. Open PDFs with pdf.js and EPUBs with epub.js.

- pdf.js loads large PDFs with range requests, which keep using the URL
  while the user reads. When one fails after the URL expires, fetch the
  document again for a fresh `url` and reopen it at the same page.
- Chat citations carry `page_number` for PDFs. EPUB citations carry only
  `section_title`; there is no precise position inside the book yet.

## Streaming chat answers

`POST /documents/{id}/query` answers as Server-Sent Events. The browser's
`EventSource` only supports GET, so read the stream with `fetch`:

```ts
const res = await fetch(`${API}/api/v1/documents/${id}/query`, {
  method: "POST",
  headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
  body: JSON.stringify({ query, conversation_id }),
  signal: abortController.signal,
});
if (!res.ok) throw await res.json(); // errors before streaming use the JSON envelope

const reader = res.body!.pipeThrough(new TextDecoderStream()).getReader();
let buffer = "";
for (;;) {
  const { value, done } = await reader.read();
  if (done) break;
  buffer += value;
  let end;
  while ((end = buffer.indexOf("\n\n")) !== -1) {
    const frame = buffer.slice(0, end);
    buffer = buffer.slice(end + 2);
    const event = /^event: (.*)$/m.exec(frame)?.[1];
    const data = JSON.parse(/^data: (.*)$/m.exec(frame)?.[1] ?? "null");
    handle(event, data); // conversation_id, delta, citations, done, error
  }
}
```

A library such as `@microsoft/fetch-event-source` does the same parsing.
Event payloads are listed in [chat.md](chat.md).

- Pass the `conversation_id` from the first event back on follow-up
  questions to continue the same conversation.
- Aborting (the user hits stop or leaves) is safe: the partial answer is
  still saved to the conversation.
- The API sends `X-Accel-Buffering: no` so nginx doesn't buffer the stream.
  Any other proxy or CDN in front of the API must not buffer
  `text/event-stream` either, or answers arrive all at once at the end.
