/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: "class",
  content: ["./static/index.html", "./static/js/**/*.js"],
  theme: {
    extend: {
      fontFamily: {
        sans: [
          "Inter",
          "Plus Jakarta Sans",
          "ui-sans-serif",
          "system-ui",
          "-apple-system",
          "BlinkMacSystemFont",
          "Segoe UI",
          "Roboto",
          "sans-serif"
        ],
        mono: [
          "JetBrains Mono",
          "ui-monospace",
          "SFMono-Regular",
          "Menlo",
          "Monaco",
          "Consolas",
          "monospace"
        ]
      },
      colors: {
        obsidian: {
          950: "#07090F",
          900: "#0D111A",
          850: "#121826",
          800: "#182032"
        },
        crimson: {
          500: "#F43F5E",
          600: "#E11D48"
        },
        coral: {
          500: "#FB7185",
          400: "#FF6B6B"
        }
      },
      boxShadow: {
        glow: "0 0 40px -10px rgba(244, 63, 94, 0.35)",
        card: "0 20px 60px -15px rgba(0, 0, 0, 0.45)"
      }
    }
  },
  plugins: []
};
