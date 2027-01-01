// The address is relative, so it also works under a secret path. Without validatorUrl: null,
// the page would send the description's address to a server of Swagger's.
SwaggerUIBundle({
  url: "openapi.json",
  dom_id: "#swagger-ui",
  deepLinking: true,
  validatorUrl: null,
});
