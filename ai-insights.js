const { createClient } = require("@supabase/supabase-js");
exports.handler = async (event) => {
  if (event.httpMethod !== "POST") return { statusCode: 405, body: "Method not allowed" };
  const auth = event.headers.authorization || "";
  const token = auth.replace(/^Bearer\s+/i, "");
  if (!token) return { statusCode: 401, body: JSON.stringify({error:"Sign in required"}) };
  const supabase = createClient(process.env.SUPABASE_URL, process.env.SUPABASE_ANON_KEY, {
    global: { headers: { Authorization: `Bearer ${token}` } }
  });
  const { data: { user }, error: userError } = await supabase.auth.getUser(token);
  if (userError || !user) return { statusCode: 401, body: JSON.stringify({error:"Invalid session"}) };
  const { data: pro, error: proError } = await supabase.rpc("has_active_pro");
  if (proError || !pro) return { statusCode: 403, body: JSON.stringify({error:"AI Insights requires an active Pro subscription"}) };
  let body; try { body = JSON.parse(event.body || "{}"); } catch { return {statusCode:400,body:JSON.stringify({error:"Invalid JSON"})}; }
  const question = String(body.question || "").trim().slice(0,1000);
  if (!question) return {statusCode:400,body:JSON.stringify({error:"Enter a question"})};
  const { data: overview } = await supabase.rpc("dashboard_overview");
  const { data: activity } = await supabase.rpc("dashboard_activity");
  const { data: forecasts } = await supabase.rpc("dashboard_forecasts");
  const prompt = `You analyze Flat.io public community analytics. The dataset is a monitored sample, not all Flat.io. Forecast confidence is data support, not probability. Never claim causation from correlation. Be concise and cite uncertainty.\\nQuestion: ${question}\\nOverview: ${JSON.stringify(overview)}\\nRecent activity: ${JSON.stringify((activity||[]).slice(-48))}\\nForecasts: ${JSON.stringify((forecasts||[]).slice(0,48))}`;
  const response = await fetch("https://api.openai.com/v1/responses", {
    method:"POST", headers:{"Authorization":`Bearer ${process.env.OPENAI_API_KEY}`,"Content-Type":"application/json"},
    body:JSON.stringify({model:process.env.OPENAI_MODEL || "gpt-4.1-mini",input:prompt,max_output_tokens:700})
  });
  const data = await response.json();
  if (!response.ok) return {statusCode:502,body:JSON.stringify({error:data.error?.message || "AI provider error"})};
  const answer = data.output?.flatMap(x=>x.content||[]).filter(x=>x.type==="output_text").map(x=>x.text).join("\\n") || "No answer returned.";
  return {statusCode:200,headers:{"Content-Type":"application/json"},body:JSON.stringify({answer})};
};