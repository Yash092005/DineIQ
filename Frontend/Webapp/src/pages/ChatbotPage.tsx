import { useState, useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { ChatMessage } from "@/components/ChatMessage";
import { ChatInput } from "@/components/ChatInput";
import { SessionControls } from "@/components/SessionControls";
import { useUser } from "@/contexts/UserContext";
import { useCart } from "@/contexts/CartContext";
import { api } from "@/api";
import {
  ChatMessage as ChatMessageType,
  ChatOrderDraftItem,
  ClientInfo,
  ChatSession,
  createSessionObject,
  saveChatToBackend,
} from "@/utils/chatUtils";
import { useToast } from "@/hooks/use-toast";
import { MessageSquare } from "lucide-react";

type OrderSubmissionPayload = {
  readonly customer_email: string;
  readonly cart_items: readonly {
    readonly Item_ID: string;
    readonly name: string;
    readonly quantity: number;
  }[];
  readonly table_number: string | number;
  readonly payment_method: "CASH";
  readonly idempotency_key: string;
};

function getOrderDraftFingerprint(
  draft: ChatOrderDraftItem[],
  customerEmail = "",
  tableNumber: string | number = ""
): string {
  const itemsPart = [...draft]
    .map(item => `${item.item_id}:${item.quantity}`)
    .sort()
    .join("|");
  return `${itemsPart}::email=${customerEmail.trim().toLowerCase()}::table=${String(tableNumber).trim()}`;
}

const ChatbotPage = () => {
  const navigate = useNavigate();
  const {
    isLoggedIn,
    guestName,
    phoneNumber,
    profile,
    authToken,
    tableNumber,
  } = useUser();

  const { items, addItem, updateQuantity, clearCart } = useCart();
  const { toast } = useToast();

  const [messages, setMessages] = useState<ChatMessageType[]>([]);
  const [clientInfo, setClientInfo] = useState<ClientInfo>({
    id: profile?.id || "",
    name: guestName || "",
    email: profile?.email || "",
    phone: phoneNumber || ""
  });
  const [sessionStartTime, setSessionStartTime] = useState<Date>(new Date());
  const [isModalOpen, setIsModalOpen] = useState(false);
  const [currentSession, setCurrentSession] = useState<ChatSession | null>(null);
  const [loading, setLoading] = useState(false);
  const [isTyping, setIsTyping] = useState(false);
  const [orderDraft, setOrderDraft] = useState<ChatOrderDraftItem[]>([]);
  const draftIdempotencyKeyRef = useRef<string | null>(null);
  const draftFingerprintRef = useRef<string>("");
  const pendingSubmissionRef = useRef<{
    fingerprint: string;
    payload: OrderSubmissionPayload;
  } | null>(null);
  const draftGenerationRef = useRef(0);
  const isConfirmingRef = useRef(false);
  const messagesEndRef = useRef<HTMLDivElement>(null);

  const clearOrderDraftState = () => {
    draftGenerationRef.current += 1;
    draftIdempotencyKeyRef.current = null;
    draftFingerprintRef.current = "";
    pendingSubmissionRef.current = null;
    setOrderDraft([]);
  };

  const applyOrderDraftUpdate = (nextDraft: ChatOrderDraftItem[]) => {
    if (nextDraft.length === 0) {
      clearOrderDraftState();
      return;
    }
    const nextFingerprint = getOrderDraftFingerprint(
      nextDraft,
      clientInfo.email || "",
      tableNumber || ""
    );
    if (!draftIdempotencyKeyRef.current || draftFingerprintRef.current !== nextFingerprint) {
      draftGenerationRef.current += 1;
      draftFingerprintRef.current = nextFingerprint;
      draftIdempotencyKeyRef.current = crypto.randomUUID();
      pendingSubmissionRef.current = null;
    }
    setOrderDraft(nextDraft);
  };

  // Regex patterns
  const emailRegex = /\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b/i;
  const phoneRegex = /(\+?\d{1,3}[-.\s]?)?(\(?\d{2,4}\)?[-.\s]?){1,2}\d{3,4}/g;

  // Initialize clientInfo from user context when login state changes
  useEffect(() => {
    if (isLoggedIn) {
      setClientInfo({
        id: profile?.id || "",
        name: guestName || "",
        email: profile?.email || "",
        phone: phoneNumber || ""
      });
    }
  }, [isLoggedIn, guestName, phoneNumber, profile]);

  // Initialize chat greeting
  useEffect(() => {
    const name = isLoggedIn && guestName && guestName !== "Guest" ? guestName : "";
    const content = name
      ? `Hello ${name}! Welcome back. I am your Restaurant concierge. How can I assist you today?`
      : `Hello! Welcome. I am your Restaurant concierge. Please provide your Name, Email, and Phone so I can assist you better.`;

    const greeting: ChatMessageType = {
      id: `msg-greet-${Date.now()}`,
      role: 'ai',
      content,
      timestamp: new Date()
    };
    setMessages([greeting]);
  }, [isLoggedIn, guestName]);

  // Auto-scroll
  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  const extractClientInfo = (content: string): ClientInfo => {
    let latestInfo = { ...clientInfo };
    let changed = false;

    if (!clientInfo.email) {
      const emailMatch = content.match(emailRegex);
      if (emailMatch) {
        latestInfo.email = emailMatch[0];
        changed = true;
      }
    }

    if (!clientInfo.phone) {
      const phoneMatch = content.match(phoneRegex);
      if (phoneMatch?.length) {
        latestInfo.phone = phoneMatch[0];
        changed = true;
      }
    }

    if (!clientInfo.name || clientInfo.name === "Guest") {
      const nameMatch = content.match(/\b[A-Z][a-z]+(?:\s[A-Z][a-z]+)?\b/);
      if (nameMatch) {
        latestInfo.name = nameMatch[0];
        changed = true;
      }
    }

    if (changed) setClientInfo(latestInfo);
    return latestInfo;
  };

  const handleSendMessage = async (content: string) => {
    const userMessage: ChatMessageType = {
      id: `msg-user-${Date.now()}`,
      role: 'user',
      content,
      timestamp: new Date()
    };
    setMessages(prev => [...prev, userMessage]);

    // Handle explicit order confirmation
    if (/^(yes|yes please|confirm|confirm order)$/i.test(content.trim()) && orderDraft.length > 0) {
      if (isConfirmingRef.current || loading) {
        return;
      }
      await handleConfirmOrder();
      return;
    }

    // Extract client info if user is a guest (and get the immediate result)
    let currentClient = clientInfo;
    if (!isLoggedIn) {
      currentClient = extractClientInfo(content);
    }

    setLoading(true);
    setIsTyping(true);
    try {
      const API_URL = import.meta.env.VITE_API_URL;
      const response = await fetch(`${API_URL}/chatbot/llm-chat`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(authToken ? { Authorization: `Bearer ${authToken}` } : {}),
        },
        body: JSON.stringify({
          chatHistory: messages.map(msg => ({ role: msg.role, text: msg.content })),
          userMessage: content,
          clientName: currentClient.name || "Guest",
          clientId: currentClient.id || null,
          clientEmail: currentClient.email || null,
          clientPhone: currentClient.phone || null,
          tableNumber: tableNumber || null,
          currentOrderDraft: orderDraft.length > 0 ? orderDraft : null
        })
      });

      if (!response.ok) throw new Error("Failed AI response");

      const data = await response.json();
      if (data.order_draft_updated) {
        applyOrderDraftUpdate(Array.isArray(data.order_draft) ? data.order_draft : []);
      }

      const aiMessage: ChatMessageType = {
        id: `msg-ai-${Date.now()}`,
        role: 'ai',
        content: data.response,
        timestamp: new Date(),
        combos: data.combos && data.combos.length > 0 ? data.combos : undefined,
      };

      setMessages(prev => [...prev, aiMessage]);
    } catch (error) {
      toast({
        title: "Error",
        description: "AI could not respond",
        variant: "destructive"
      });
      console.error(error);
    } finally {
      setLoading(false);
      setIsTyping(false);
    }
  };

  const resetChat = () => {
    const name = isLoggedIn && guestName && guestName !== "Guest" ? guestName : "";
    const content = name
      ? `Hello ${name}! Welcome back. I am your Restaurant concierge. How can I assist you today?`
      : `Hello! Welcome. I am your Restaurant concierge. Please provide your Name, Email, and Phone so I can assist you better.`;

    setMessages([{
      id: `msg-greet-${Date.now()}`,
      role: 'ai',
      content,
      timestamp: new Date()
    }]);

    if (!isLoggedIn) {
      setClientInfo({ id: "", name: "", email: "", phone: "" });
    } else {
      setClientInfo({
        id: profile?.id || "",
        name: guestName || "",
        email: profile?.email || "",
        phone: phoneNumber || ""
      });
    }

    setSessionStartTime(new Date());
    clearOrderDraftState();
  };

  const handleStartNew = () => {
    if (messages.length > 1) {
      if (!window.confirm("Start new chat? The current session will be lost.")) return;
    }
    resetChat();
    toast({ title: "New chat session started" });
  };

  const handleEndChat = () => {
    saveSession();
  };

  const saveSession = async () => {
    try {
      const session = createSessionObject(
        messages,
        clientInfo,
        sessionStartTime
      );

      const result = await saveChatToBackend(session, authToken);

      if (result.status === "success") {
        setCurrentSession(session);
        setIsModalOpen(true);
        resetChat(); // Clear history in background immediately
        toast({
          title: "Chat saved",
          description: `Chat ID: ${result.chatId}`
        });
      } else if (result.status === "ignored") {
        resetChat(); // Clear history even for guests
        toast({
          title: "Session Ended",
          description: "Chat history for guests is not saved. Sign up to keep track of your transcripts.",
          variant: "destructive"
        });
      } else {
        toast({
          title: "Error saving chat",
          description: result.message || "Unknown error",
          variant: "destructive"
        });
      }
    } catch (error) {
      toast({
        title: "Error saving chat",
        description: "Unexpected failure",
        variant: "destructive"
      });
    }
  };

  const handleCloseModal = () => {
    setIsModalOpen(false);
    resetChat();
  };

  const handleConfirmOrder = async () => {
    if (!orderDraft.length || isConfirmingRef.current) return;

    if (!tableNumber) {
      toast({
        title: "Table number required",
        description: "Please provide your table number before ordering.",
        variant: "destructive",
      });
      return;
    }

    isConfirmingRef.current = true;
    setLoading(true);

    try {
      const confirmed = window.confirm(
        `Confirm your order of ${orderDraft.length} item(s) for Table ${tableNumber}?`
      );

      if (!confirmed) return;

      const currentEmail = clientInfo.email || "";
      const currentFingerprint = getOrderDraftFingerprint(
        orderDraft,
        currentEmail,
        tableNumber
      );

      let submissionPayload: OrderSubmissionPayload;
      if (
        pendingSubmissionRef.current &&
        pendingSubmissionRef.current.fingerprint === currentFingerprint
      ) {
        // Retry of the exact same order: reuse the frozen immutable snapshot & key
        submissionPayload = pendingSubmissionRef.current.payload;
      } else {
        if (!draftIdempotencyKeyRef.current || draftFingerprintRef.current !== currentFingerprint) {
          draftGenerationRef.current += 1;
          draftFingerprintRef.current = currentFingerprint;
          draftIdempotencyKeyRef.current = crypto.randomUUID();
        }
        const frozenItems = Object.freeze(
          orderDraft.map(item =>
            Object.freeze({
              Item_ID: item.item_id,
              name: item.name,
              quantity: item.quantity,
            })
          )
        );
        submissionPayload = Object.freeze({
          customer_email: currentEmail,
          cart_items: frozenItems,
          table_number: tableNumber,
          payment_method: "CASH" as const,
          idempotency_key: draftIdempotencyKeyRef.current,
        });
        pendingSubmissionRef.current = {
          fingerprint: currentFingerprint,
          payload: submissionPayload,
        };
      }

      const submissionGeneration = draftGenerationRef.current;
      const result = await api.placeOrder(submissionPayload);

      if (result?.status !== "success") {
        throw new Error(result?.detail || "Order placement failed");
      }

      // Only clear if the draft was not replaced by a newer draft while in flight
      if (draftGenerationRef.current === submissionGeneration) {
        clearOrderDraftState();
      } else if (pendingSubmissionRef.current?.payload.idempotency_key === submissionPayload.idempotency_key) {
        pendingSubmissionRef.current = null;
      }

      toast({
        title: "Order placed successfully!",
        description: `Order ID: ${result.order_id}`,
      });
    } catch (error) {
      toast({
        title: "Order failed",
        description: error instanceof Error ? error.message : "Please try again.",
        variant: "destructive",
      });
    } finally {
      isConfirmingRef.current = false;
      setLoading(false);
    }
  };

  return (
    <div className="flex flex-col h-screen bg-background">
      <div className="p-4">
        <button
          onClick={() => navigate("/home")}
          className="px-4 py-2 bg-primary text-primary-foreground rounded-xl hover:bg-primary/80 transition"
        >
          ← Back to Home
        </button>
      </div>

      <div className="border-b border-border bg-card shadow-sm">
        <div className="container mx-auto px-4 py-4">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-full bg-primary flex items-center justify-center">
              <MessageSquare className="h-5 w-5 text-primary-foreground" />
            </div>
            <div>
              <h1 className="text-xl font-semibold text-foreground">AI Chat Assistant</h1>
              <p className="text-sm text-muted-foreground">Personalized Concierge</p>
            </div>
          </div>
        </div>
      </div>

      <div className="container mx-auto px-4">
        <SessionControls
          onStartNew={handleStartNew}
          onEndChat={handleEndChat}
          hasMessages={messages.length > 1}
        />
      </div>

      <div className="flex-1 overflow-y-auto container mx-auto px-4 py-6">
        <div className="max-w-4xl mx-auto">
          {messages.map(msg => (
            <ChatMessage key={msg.id} message={msg} onSend={handleSendMessage} />
          ))}

          {isTyping && (
            <div className="flex items-center gap-3 px-4 py-3 my-3 rounded-xl bg-muted/60 w-fit animate-in fade-in duration-300">
              <span className="text-sm text-muted-foreground">
                AI Assistant is typing
              </span>
              <span className="flex gap-1">
                <span className="w-2 h-2 rounded-full bg-primary animate-bounce [animation-delay:0ms]" />
                <span className="w-2 h-2 rounded-full bg-primary animate-bounce [animation-delay:150ms]" />
                <span className="w-2 h-2 rounded-full bg-primary animate-bounce [animation-delay:300ms]" />
              </span>
            </div>
          )}

          {orderDraft.length > 0 && (
            <div className="my-4 rounded-xl border border-border bg-card p-4 shadow-sm">
              <h2 className="text-lg font-semibold mb-3">
                Your Order Summary 🍽️
              </h2>

              {orderDraft.map(item => (
                <div
                  key={item.item_id}
                  className="flex justify-between gap-4 py-2 border-b border-border"
                >
                  <div>
                    <p className="font-medium">{item.name}</p>
                    <p className="text-sm text-muted-foreground">
                      KSh{item.unit_price} × {item.quantity}
                    </p>
                  </div>

                  <p className="font-medium">
                    KSh{item.unit_price * item.quantity}
                  </p>
                </div>
              ))}

              <div className="flex justify-between font-semibold mt-4">
                <span>Subtotal</span>
                <span>
                  KSh{orderDraft.reduce(
                    (total, item) => total + item.unit_price * item.quantity,
                    0
                  )}
                </span>
              </div>

              <p className="text-sm text-muted-foreground mt-2">
                Table Number: {tableNumber || "Not provided"}
              </p>
              <button
                onClick={handleConfirmOrder}
                disabled={loading || !tableNumber}
                className="w-full mt-4 py-3 rounded-xl bg-primary text-primary-foreground font-semibold disabled:opacity-50"
              >
                {loading ? "Placing Order..." : "Confirm & Place Order"}
              </button>
            </div>
          )}

          <div ref={messagesEndRef} />
        </div>
      </div>

      <div className="container mx-auto px-4 pb-4">
        <div className="max-w-4xl mx-auto">
          <ChatInput onSend={handleSendMessage} disabled={loading} />
        </div>
      </div>
    </div>
  );
};

export default ChatbotPage;
