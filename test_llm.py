import requests
key = ""
for line in open(".env", encoding="utf-8"):
    if line.startswith("DEEPSEEK_API_KEY="):
        key = line.strip().split("=", 1)[1]
print("key 长度:", len(key), "开头:", key[:3])
r = requests.post("https://api.deepseek.com/chat/completions",
    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    json={"model": "deepseek-chat",
          "messages": [{"role": "user", "content": "回复两个字：通了"}],
          "max_tokens": 20})
print(r.status_code, r.json())