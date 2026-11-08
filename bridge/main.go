// WhatsApp → JSONL bridge, built on whatsmeow (multi-device client).
//
// Pairs once as a linked device (QR on first run), then appends every
// incoming message — plus the history-sync blob WhatsApp pushes at pairing —
// to data/raw/whatsapp-live/YYYY-MM-DD.jsonl. The Python importer
// (ingest/whatsapp_live.py) normalizes those records into store.sqlite;
// this process never touches the corpus directly.
//
// Session state lives in data/wa-session/store.db. Delete it to re-pair.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"sync"
	"syscall"
	"time"

	"github.com/mdp/qrterminal/v3"
	"rsc.io/qr"
	"go.mau.fi/whatsmeow"
	waE2E "go.mau.fi/whatsmeow/proto/waE2E"
	waWeb "go.mau.fi/whatsmeow/proto/waWeb"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"

	_ "github.com/mattn/go-sqlite3"
)

// Record is one JSONL line. Field names are the contract with
// ingest/whatsapp_live.py.
type Record struct {
	Kind       string `json:"kind"` // "message" | "contact"
	JID        string `json:"jid,omitempty"`         // contact records
	Name       string `json:"name,omitempty"`        // contact records
	ID         string `json:"id"`
	ChatJID    string `json:"chat_jid"`
	ChatName   string `json:"chat_name,omitempty"`
	Group      bool   `json:"group"`
	SenderJID  string `json:"sender_jid,omitempty"`
	SenderName string `json:"sender_name,omitempty"`
	TS         int64  `json:"ts"` // unix seconds
	FromMe     bool   `json:"from_me"`
	System     bool   `json:"system,omitempty"`
	Media      bool   `json:"media,omitempty"`
	Body       string `json:"body"`
}

type sink struct {
	dir string
	mu  sync.Mutex
	f   *os.File
	day string
}

func (s *sink) write(rec Record) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	day := time.Now().UTC().Format("2006-01-02")
	if s.f == nil || s.day != day {
		if s.f != nil {
			s.f.Close()
		}
		if err := os.MkdirAll(s.dir, 0o755); err != nil {
			return err
		}
		f, err := os.OpenFile(filepath.Join(s.dir, day+".jsonl"),
			os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
		if err != nil {
			return err
		}
		s.f, s.day = f, day
	}
	return json.NewEncoder(s.f).Encode(rec)
}

func (s *sink) close() {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.f != nil {
		s.f.Close()
	}
}

func messageBody(m *waE2E.Message) (string, bool) {
	if m == nil {
		return "", false
	}
	if t := m.GetConversation(); t != "" {
		return t, false
	}
	if ext := m.GetExtendedTextMessage(); ext != nil {
		return ext.GetText(), false
	}
	type capper interface{ GetCaption() string }
	for _, mm := range []capper{
		m.GetImageMessage(), m.GetVideoMessage(), m.GetDocumentMessage(),
	} {
		if mm != nil {
			if c := mm.GetCaption(); c != "" {
				return c + "\n<Media omitted>", true
			}
			return "<Media omitted>", true
		}
	}
	if m.GetAudioMessage() != nil || m.GetStickerMessage() != nil {
		return "<Media omitted>", true
	}
	if loc := m.GetLocationMessage(); loc != nil {
		return fmt.Sprintf("<location: %s %s>", loc.GetName(), loc.GetAddress()), false
	}
	return "", false
}

type bridge struct {
	cli       *whatsmeow.Client
	sink      *sink
	names     map[string]string // chat jid -> display name (groups + contacts)
	namesMu   sync.Mutex
	pairPhone string // if set, request a pairing code once connected
}

func (b *bridge) chatName(jid types.JID) string {
	b.namesMu.Lock()
	defer b.namesMu.Unlock()
	if n, ok := b.names[jid.String()]; ok && n != "" {
		return n
	}
	if jid.Server == types.GroupServer {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if info, err := b.cli.GetGroupInfo(ctx, jid); err == nil && info.Name != "" {
			b.names[jid.String()] = info.Name
			return info.Name
		}
	}
	return ""
}

func (b *bridge) noteName(jid types.JID, name string) {
	if name == "" {
		return
	}
	b.namesMu.Lock()
	b.names[jid.String()] = name
	b.namesMu.Unlock()
}

// record builds the JSONL shape shared by live and history-sync messages.
func (b *bridge) record(chatJID, senderJID types.JID, id string, ts time.Time,
	fromMe, system bool, pushName, chatNameHint string, m *waE2E.Message) *Record {

	if id == "" || m == nil {
		return nil
	}
	// Reactions, revokes, edits arrive as protocol/reaction wrappers — skip.
	if m.GetProtocolMessage() != nil || m.GetReactionMessage() != nil {
		return nil
	}
	body, media := messageBody(m)
	if body == "" && !media && !system {
		return nil
	}
	group := chatJID.Server == types.GroupServer
	chatName := chatNameHint
	if chatName == "" && !group {
		chatName = pushName
	}
	rec := &Record{
		Kind:     "message",
		ID:       id,
		ChatJID:  chatJID.String(),
		ChatName: chatName,
		Group:    group,
		TS:       ts.Unix(),
		FromMe:   fromMe,
		System:   system,
		Media:    media,
		Body:     body,
	}
	if !senderJID.IsEmpty() {
		rec.SenderJID = senderJID.String()
	}
	if !fromMe {
		rec.SenderName = pushName
	}
	return rec
}

// fromWeb converts a history-sync waWeb.WebMessageInfo to a Record.
func (b *bridge) fromWeb(wm *waWeb.WebMessageInfo, chatNameHint string) *Record {
	key := wm.GetKey()
	if key == nil {
		return nil
	}
	chatJID, err := types.ParseJID(key.GetRemoteJID())
	if err != nil {
		return nil
	}
	var sender types.JID
	if !key.GetFromMe() {
		if p := wm.GetParticipant(); p != "" {
			sender, _ = types.ParseJID(p)
		} else if p := key.GetParticipant(); p != "" {
			sender, _ = types.ParseJID(p)
		} else {
			sender = chatJID // DM: chat peer is the sender
		}
	}
	return b.record(chatJID, sender, key.GetID(),
		time.Unix(int64(wm.GetMessageTimestamp()), 0),
		key.GetFromMe(),
		wm.GetMessageStubType() != waWeb.WebMessageInfo_UNKNOWN,
		wm.GetPushName(), chatNameHint, wm.GetMessage())
}

// dumpContacts emits one {"kind":"contact"} record per known JID so the
// importer can name threads/senders (lid JIDs, masked pushnames) that never
// carry a name inline.
func (b *bridge) dumpContacts() {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	contacts, err := b.cli.Store.Contacts.GetAllContacts(ctx)
	if err != nil {
		fmt.Fprintln(os.Stderr, "contacts:", err)
		return
	}
	n := 0
	for jid, info := range contacts {
		name := info.FullName
		if name == "" {
			name = info.PushName
		}
		if name == "" {
			name = info.BusinessName
		}
		if name == "" {
			continue
		}
		if err := b.sink.write(Record{
			Kind: "contact", JID: jid.String(), Name: name,
		}); err == nil {
			n++
		}
	}
	fmt.Fprintf(os.Stderr, "contacts: wrote %d names\n", n)
}

func (b *bridge) onEvent(evt interface{}) {
	switch v := evt.(type) {
	case *events.Message:
		// Skip status broadcasts and broadcast lists — not conversations.
		if v.Info.Chat.Server == types.BroadcastServer {
			return
		}
		rec := b.record(v.Info.Chat, v.Info.Sender, v.Info.ID,
			v.Info.Timestamp, v.Info.IsFromMe, false,
			v.Info.PushName, b.chatName(v.Info.Chat), v.Message)
		if rec == nil {
			break
		}
		if err := b.sink.write(*rec); err != nil {
			fmt.Fprintln(os.Stderr, "sink write:", err)
		}
	case *events.HistorySync:
		n := 0
		for _, conv := range v.Data.GetConversations() {
			jid, err := types.ParseJID(conv.GetID())
			if err != nil {
				continue
			}
			name := conv.GetDisplayName()
			if name == "" {
				name = conv.GetName()
			}
			b.noteName(jid, name)
			for _, hm := range conv.GetMessages() {
				if rec := b.fromWeb(hm.GetMessage(), name); rec != nil {
					if err := b.sink.write(*rec); err != nil {
						fmt.Fprintln(os.Stderr, "sink write:", err)
					}
					n++
				}
			}
		}
		fmt.Fprintf(os.Stderr, "history sync: %d messages\n", n)
	case *events.Connected, *events.PushNameSetting:
		fmt.Fprintln(os.Stderr, "whatsapp: connected")
		go b.dumpContacts()
		if b.pairPhone != "" {
			go func() {
				ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
				defer cancel()
				code, err := b.cli.PairPhone(ctx, b.pairPhone, true,
					whatsmeow.PairClientChrome, "Grand Vizier (Linux)")
				if err != nil {
					fmt.Fprintln(os.Stderr, "pair-phone failed:", err)
					return
				}
				fmt.Println("\nPairing code — in WhatsApp: Linked devices → " +
					"Link a device → 'Link with phone number instead':\n\n  " + code + "\n")
			}()
		}
	case *events.LoggedOut:
		fmt.Fprintln(os.Stderr,
			"whatsapp: LOGGED OUT — delete data/wa-session and re-run pairing")
	case *events.StreamError, *events.TemporaryBan:
		fmt.Fprintf(os.Stderr, "whatsapp: stream event: %v\n", v)
	}
}

func writeQRPNG(code, path string) {
	c, err := qr.Encode(code, qr.L)
	if err != nil {
		fmt.Fprintln(os.Stderr, "qr encode:", err)
		return
	}
	png := c.PNG()
	if err := os.WriteFile(path, png, 0o600); err != nil {
		fmt.Fprintln(os.Stderr, "qr write:", err)
		return
	}
	fmt.Println("QR written to", path)
	exec.Command("xdg-open", path).Start()
}

func main() {
	root := flag.String("root", ".", "repo root (data dir lives under it)")
	pairPhone := flag.String("pair-phone", "",
		"E.164 phone number for code pairing (e.g. 15551234567) instead of QR")
	flag.Parse()
	sessionDB := filepath.Join(*root, "data", "wa-session", "store.db")
	liveDir := filepath.Join(*root, "data", "raw", "whatsapp-live")
	if err := os.MkdirAll(filepath.Dir(sessionDB), 0o700); err != nil {
		panic(err)
	}

	ctx := context.Background()
	log := waLog.Stdout("wa-bridge", "INFO", false)
	container, err := sqlstore.New(ctx, "sqlite3",
		"file:"+sessionDB+"?_foreign_keys=on&_journal_mode=WAL", log)
	if err != nil {
		panic(err)
	}
	device, err := container.GetFirstDevice(ctx)
	if err != nil {
		panic(err)
	}
	cli := whatsmeow.NewClient(device, log)
	br := &bridge{cli: cli, sink: &sink{dir: liveDir}, names: map[string]string{}}
	cli.AddEventHandler(br.onEvent)

	if cli.Store.ID == nil {
		if *pairPhone != "" {
			br.pairPhone = *pairPhone
			fmt.Println("requesting pairing code once connected…")
			if err := cli.Connect(); err != nil {
				panic(err)
			}
		} else {
			qrPath := filepath.Join(filepath.Dir(sessionDB), "qr.png")
			qrChan, _ := cli.GetQRChannel(ctx)
			if err := cli.Connect(); err != nil {
				panic(err)
			}
			for evt := range qrChan {
				if evt.Event == "code" {
					fmt.Println("\nScan with WhatsApp → Linked devices → Link a device:")
					qrterminal.GenerateHalfBlock(evt.Code, qrterminal.L, os.Stdout)
					writeQRPNG(evt.Code, qrPath)
				} else {
					fmt.Println("login event:", evt.Event)
				}
			}
		}
	} else if err := cli.Connect(); err != nil {
		panic(err)
	}

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, os.Interrupt, syscall.SIGTERM)
	<-sig
	cli.Disconnect()
	br.sink.close()
}
