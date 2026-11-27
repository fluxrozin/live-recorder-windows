window.addEventListener("DOMContentLoaded", () => {
  if (typeof window.SwaggerUIBundle === "function") {
    window.SwaggerUIBundle({
      url: "/openapi.json",
      dom_id: "#swagger-ui",
      presets: [window.SwaggerUIBundle.presets.apis],
      layout: "BaseLayout",
    });
  }
});
