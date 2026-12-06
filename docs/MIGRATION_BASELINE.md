# Runtime compatibility

The update archive preserves the installed source bundle membership. An
update carries forward compatible local resources under the installer's
existing inventory contract. The LCD and browser remain separate supervised
processes. The application and update worker use coordinated trial,
confirmation and rollback.

See [Runtime resources](../deployment/runtime-resources-v1.json) for
dependency and local-input boundaries. Cabinet inventories and operator
receipts are maintained separately from release assets.
