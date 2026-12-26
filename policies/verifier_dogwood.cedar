// Default-deny Dogwood policy for strands-agents/box wrapping the Goose Verifier.
// Verifier can read cloned bank repositories in /opt/circulex/workspace, run
// read-only inspection commands, and write ONLY under /opt/circulex/workspace/.circulex/.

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
    context.input.path == "~/.cache" ||
    context.input.path like "~/.cache/*" ||
    context.input.path == "~/.local" ||
    context.input.path like "~/.local/*" ||
    context.input.path == "/tmp" ||
    context.input.path like "/tmp/*"
};

@id("workspace_circulex_write")
permit (principal, action in [Box::Action::"fs:write", Box::Action::"fs:delete", Box::Action::"fs:move"], resource)
when {
    context.input.path == "/opt/circulex/workspace/.circulex" ||
    context.input.path like "/opt/circulex/workspace/.circulex/*" ||
    context.input.path like "~/.cache/*" ||
    context.input.path like "/tmp/*"
};

@id("deny_repo_git_write")
forbid (principal, action in [Box::Action::"fs:write", Box::Action::"fs:delete", Box::Action::"fs:move"], resource)
when {
    context.input.path like "/opt/circulex/workspace/*/.git" ||
    context.input.path like "/opt/circulex/workspace/*/.git/*"
};

@id("deny_outer_secrets")
forbid (principal, action in [Box::Action::"fs:read", Box::Action::"fs:write", Box::Action::"fs:delete", Box::Action::"fs:move"], resource)
when {
    context.input.path == "/opt/circulex/sandbox.env" ||
    context.input.path like "/opt/circulex/sandbox.env*" ||
    context.input.path == "/opt/circulex/state" ||
    context.input.path like "/opt/circulex/state/*" ||
    context.input.path == "/opt/circulex/circulars" ||
    context.input.path like "/opt/circulex/circulars/*" ||
    context.input.path == "~/.ssh" ||
    context.input.path like "~/.ssh/*" ||
    context.input.path == "~/.aws" ||
    context.input.path like "~/.aws/*"
};

@id("https_egress_connect")
permit (principal, action == Box::Action::"net:connect", resource)
when { context.input.port == 443 };

@id("https_egress_http")
permit (principal, action == Box::Action::"http:request", resource);

@id("deny_imds_local_github_aws_connect")
forbid (principal, action == Box::Action::"net:connect", resource)
when {
    context.input.host == "169.254.169.254" ||
    context.input.host == "localhost" ||
    context.input.host == "127.0.0.1" ||
    context.input.host == "::1" ||
    context.input.host like "*github.com" ||
    context.input.host like "*amazonaws.com"
};

@id("deny_imds_local_github_aws_http")
forbid (principal, action == Box::Action::"http:request", resource)
when {
    context.input.host == "169.254.169.254" ||
    context.input.host == "localhost" ||
    context.input.host == "127.0.0.1" ||
    context.input.host == "::1" ||
    context.input.host like "*github.com" ||
    context.input.host like "*amazonaws.com"
};
