import { Card, CardContent, Stack, Typography } from "@mui/material";

const FAQ = [
  {
    q: "What file types can I upload?",
    a: "PDF, DOCX, TXT and Markdown for requirements, and JSON or CSV for Jira exports. You can also attach an app or a video, but QTXpert does not look inside those, so describe what to test.",
  },
  {
    q: "Can I paste a Jira, Confluence or website link?",
    a: "Yes, if anyone can open the page without signing in. QTXpert reads its text and tells you when it cannot. Export a private page and add it as a document instead.",
  },
  {
    q: "Which AI provider is used?",
    a: "Your server administrator chooses it. Administrators and QA leads can see and test it under Settings, AI provider.",
  },
  {
    q: "What export formats are supported?",
    a: "Excel, CSV and JSON. Open a design set in Test Design and use the download buttons above the cases. Most test management tools can import the Excel or CSV file.",
  },
  {
    q: "How are automation candidates identified?",
    a: "Each generated test case is flagged by the agent based on stability, repeatability, and ROI of automating that scenario.",
  },
];

export default function HelpPage() {
  return (
    <Stack spacing={2}>
      <Typography variant="h5" sx={{ fontWeight: 700 }}>
        Help
      </Typography>
      <Stack spacing={1}>
        {FAQ.map((item) => (
          <Card key={item.q} sx={{ borderRadius: 3 }}>
            <CardContent>
              <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
                {item.q}
              </Typography>
              <Typography variant="body2" color="text.secondary">
                {item.a}
              </Typography>
            </CardContent>
          </Card>
        ))}
      </Stack>
    </Stack>
  );
}
