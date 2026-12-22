`chat_request.json` and `responses_request.json` are the exact bodies trot sends to the two
APIs. `chat_response.sse` is a streamed reply written by hand after the OpenRouter and OpenAI
documentation.

`scripts/record_sample.py` makes one real call and saves the real pair next to these as
`live_request.json` and `live_response.sse`; the tests pick them up when they exist.
No file here may contain a key.
