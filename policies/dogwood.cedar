// Default-deny Dogwood policy for strands-agents/box wrapping Goose.
// Coding agents can read/write only inside the global workspace containing
// cloned bank repositories, and have zero access to outer credentials or GitHub.

@id("shell_commands")
permit (principal, action == Box::Action::"shell:exec", resource);

@id("dev_null")
permit (principal, action in [Box::Action::"fs:read", Box::Action::"fs:write"], resource)
when { context.input.path == "/dev/null" };

@id("workspace_read")
permit (principal, action == Box::Action::"fs:read", resource)
when {
    context.input.path == "/opt/circulex/workspace" ||
    context.input.path like "/opt/circulex/workspace/*" ||
    context.input.path like "/home/ubuntu/.cache/*" ||
    context.input.path like "/home/ubuntu/.local/*" ||
    context.input.path like "/tmp/*"
};

@id("workspace_write")
permit (principal, action == Box::Action::"fs:write", resource)
when {
    context.input.path like "/opt/circulex/workspace/*" ||
    context.input.path like "/home/ubuntu/.cache/*" ||
    context.input.path like "/tmp/*"
};

@id("deny_outer_secrets")
forbid (principal, action, resource)
when {
    context.input.path like "/opt/circulex/sandbox.env*" ||
    context.input.path like "/opt/circulex/state/*" ||
    context.input.path like "/opt/circulex/circulars/*" ||
    context.input.path like "/home/ubuntu/.ssh/*" ||
    context.input.path like "/home/ubuntu/.aws/*"
};

@id("https_egress_connect")
permit (principal, action == Box::Action::"net:connect", resource)
when { context.input.port == 443 };

@id("https_egress_http")
permit (principal, action == Box::Action::"http:request", resource);

@id("deny_imds_local_github_aws")
forbid (principal, action in [Box::Action::"net:connect", Box::Action::"http:request"], resource)
when {
    context.input.host == "169.254.169.254" ||
    context.input.host == "localhost" ||
    context.input.host == "127.0.0.1" ||
    context.input.host like "*github.com" ||
    context.input.host like "*amazonaws.com"
};
