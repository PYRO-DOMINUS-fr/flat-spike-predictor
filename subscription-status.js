const { createClient } = require("@supabase/supabase-js");
exports.handler = async (event) => {
 const token=(event.headers.authorization||"").replace(/^Bearer\s+/i,"");
 if(!token)return {statusCode:401,body:JSON.stringify({error:"Sign in required"})};
 const sb=createClient(process.env.SUPABASE_URL,process.env.SUPABASE_ANON_KEY,{global:{headers:{Authorization:`Bearer ${token}`}}});
 const {data:{user},error}=await sb.auth.getUser(token);
 if(error||!user)return {statusCode:401,body:JSON.stringify({error:"Invalid session"})};
 const {data:pro}=await sb.rpc("has_active_pro");
 return {statusCode:200,body:JSON.stringify({pro:!!pro})};
};