{ lib }:

{
  # Karabiner matches bundle identifiers as regular expressions.
  frontmostApplication = bundleIds: {
    type = "frontmost_application_if";
    bundle_identifiers = map (id: "^${lib.escapeRegex id}$") bundleIds;
  };

  device = identifiers: {
    type = "device_if";
    identifiers = [ identifiers ];
  };
}
