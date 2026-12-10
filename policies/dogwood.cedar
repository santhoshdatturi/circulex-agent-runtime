// Default-deny Cedar policy for strands-agents/box wrapping Goose/Kilo.
// Coding agents can read/write only inside the global workspace containing
// cloned bank repositories, and have zero access to outer credentials or GitHub.

permit (
    principal,
    action == Action::"fs:read",
    resource
) when {
    resource.path like "/opt/circulex/workspace/*" ||
    resource.path like "/home/ubuntu/.cache/*" ||
    resource.path like "/home/ubuntu/.local/*" ||
    resource.path like "/tmp/*"
};

permit (
    principal,
    action == Action::"fs:write",
    resource
) when {
    resource.path like "/opt/circulex/workspace/*" ||
    resource.path like "/home/ubuntu/.cache/*" ||
    resource.path like "/tmp/*"
};

forbid (
    principal,
    action,
    resource
) when {
    resource.path like "/opt/circulex/sandbox.env*" ||
    resource.path like "/opt/circulex/state/*" ||
    resource.path like "/opt/circulex/circulars/*" ||
    resource.path like "/home/ubuntu/.ssh/*" ||
    resource.path like "/home/ubuntu/.aws/*"
};

forbid (
    principal,
    action == Action::"net:connect",
    resource
) when {
    resource.host == "169.254.169.254" ||
    resource.host like "*github.com" ||
    resource.host like "*amazonaws.com"
};
