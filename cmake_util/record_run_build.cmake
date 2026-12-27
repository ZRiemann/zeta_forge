# Called by POST_BUILD only. Keep the record format in sync with run_identity.py.
file(SHA256 "${metadata}/inputs" inputs)
file(SHA256 "${executable}" binary)
file(WRITE "${metadata}/built.tmp" "{\"inputs\":\"${inputs}\",\"executable\":\"${binary}\"}\n")
file(RENAME "${metadata}/built.tmp" "${metadata}/built.json")
