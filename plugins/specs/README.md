# Adapter specs (not a plugin)

Design specifications for upcoming transport/adapter plugins. Each file is a
written contract — the implementation lands as its own plugin folder in this
repository.

- [max-adapter.md](max-adapter.md) — MAX messenger adapter
- [wechat-adapter.md](wechat-adapter.md) — WeChat adapter
- [whatsapp-adapter.md](whatsapp-adapter.md) — WhatsApp adapter

There is no `plugin.yaml` here on purpose: nothing in this folder is loaded
by the kernel.